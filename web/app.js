'use strict';
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const icon = (name, cls = '') => `<svg class="${cls}"><use href="#i-${name}"/></svg>`;
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels = {not_run:'未执行',idle:'等待签到',running:'正在签到',queued:'排队中',success:'签到成功',already_checked:'今日已签到',synced:'状态已同步',manual_required:'需要处理',failed:'签到失败',interrupted:'已中断'};
const triggerLabel = (trigger, short=false) => ({manual:short?'手动':'手动执行',reauth:short?'授权':'重新授权'}[trigger] || (short?'定时':'定时执行'));
const allProviders = () => state.data?.providers || [];
const providers = () => allProviders().filter(p=>p.active!==false);
const providerName = id => esc(allProviders().find(p=>p.id===id)?.name || id || '未知平台');
const isOAuth = method => ['github','linuxdo'].includes(method);
const isBrowser = method => isOAuth(method) || method==='manual';
const currencyLabel = unit => unit?.startsWith('credits:') ? `${providerName(unit.slice(8))} · 积分` : ({USD:'USD',CNY:'CNY',credits:'积分'}[unit]||'USD');
const money = (n,unit='USD') => n == null ? '—' : `${unit==='CNY'?'¥':unit.startsWith('credits')?'':'$'}${Number(n).toFixed(2)}${unit.startsWith('credits')?' 积分':''}`;
const authLabel = a => (a.auth_mode === 'password' ? '账号密码'
  : a.login_via === 'github' ? 'GitHub 授权'
  : a.login_via === 'linuxdo' ? 'LinuxDO 授权'
  : a.login_via === 'manual' ? '浏览器登录'
  : 'Session') + `<small class="account-proxy">${a.proxy?.mode==='custom'?'自定义代理':a.proxy?.mode==='direct'?'直连':'默认网络'}</small>`;
const state = {data:null, currency:'USD', view:'overview', filter:'all', query:'', editing:null, busy:false, loginMethod:'github', loginSession:null, reauth:false, connecting:null, targetProvider:null, selectedProviders:[], loginQueue:null, update:null, updateDismissed:null, updating:false};
let toastTimer, loginPoll, updatePoll, updateChecked=false;
function toast(message){ const el=$('#toast'); el.textContent=message; el.classList.add('show'); clearTimeout(toastTimer); toastTimer=setTimeout(()=>el.classList.remove('show'),3300); }
async function api(path, options={}) {
  const method=options.method || 'GET';
  const response=await fetch(path,{method,headers:method==='GET'?{}:{'Content-Type':'application/json','X-CSRF-Token':state.data.csrf_token},body:options.body?JSON.stringify(options.body):undefined,signal:options.signal});
  if(!response.ok){let msg='请求未完成';try{const b=await response.json();msg=typeof b.detail==='string'?b.detail:'请检查填写内容';}catch{}const error=new Error(msg);error.definitive=response.status>=400&&response.status<500;throw error;}
  return response.json();
}
async function refresh(silent=false){
  try{const res=await fetch('/api/bootstrap'); if(!res.ok)throw new Error(); state.data=await res.json(); render(); noticeNewPending(); if(!updateChecked){updateChecked=true;checkUpdate();} }
  catch{if(!silent)toast('无法连接本地服务，请确认启动窗口仍在运行。')}
}
function timeLabel(value, date=false){
  if(!value)return '尚未执行';
  const d=new Date(value); if(Number.isNaN(d.getTime()))return '—';
  const diff=d-Date.now();
  if(diff>0&&diff<86400000){const h=Math.floor(diff/3600000),m=Math.max(1,Math.floor(diff%3600000/60000));return h?`${h} 小时 ${m} 分后`:`${m} 分钟后`;}
  return d.toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
}
function nextRun(){return state.data.accounts.filter(a=>a.enabled&&a.next_run).sort((a,b)=>a.next_run.localeCompare(b.next_run))[0];}
function metric(title,value,note,ico){return `<div class="metric"><div class="metric-top"><span>${title}</span><span class="metric-icon">${icon(ico)}</span></div><div class="metric-value">${value}</div><div class="metric-note">${note}</div></div>`;}
function stats(){const s={...state.data.stats,...state.data.amounts?.[state.currency]};const n=state.data.accounts.length;return `<section class="metrics">
  ${metric('当前总余额',s.balance==null?'<span style="color:#b3bbb5">—</span>':money(s.balance,state.currency),s.balance==null?'添加账号后，从这里掌握额度':'已同步账号的余额合计','wallet')}
  ${metric('今日已领取',money(s.today_reward,state.currency),s.today_reward?'仅统计有额度佐证的到账':'暂无可确认的额度到账','trend')}
  ${metric('今日完成',`${s.today_completed}<small> / ${n}</small>`,n?'成功、已签到或状态同步':'等待添加第一个账号','check')}
  ${metric('管理账号',`${n}<small> 个</small>`,`${state.data.accounts.filter(a=>a.enabled).length} 个已启用自动签到`,'layers')}</section>`;}
function chart(){const trend=state.data.trends?.[state.currency]||state.data.trend;const max=Math.max(1,...trend.map(t=>t.reward));const has=trend.some(t=>t.runs);return `<section class="panel"><div class="panel-head"><div><div class="panel-title">额度变化</div><div class="panel-sub">最近 7 天 · 以站点实际返回为准</div></div><span class="panel-sub">单位 / ${currencyLabel(state.currency)}</span></div><div class="chart-wrap"><div class="chart-y"><span>${money(max,state.currency)}</span><span>${money(max/2,state.currency)}</span><span>0</span></div><div class="chart-bars">${trend.map((t,i)=>`<div class="bar-day"><div class="bar-track"><div class="bar" style="height:${t.reward?Math.max(8,t.reward/max*100):1}%">${t.reward?`<span class="bar-value">+${money(t.reward,state.currency)}</span>`:''}</div></div><label>${i===6?'今天':t.date}</label></div>`).join('')}</div>${has?'':`<div class="chart-empty">${icon('trend')}<span>完成首次签到后，这里会记录额度轨迹</span></div>`}</div></section>`;}
function schedule(){const s=state.data.settings,n=nextRun();return `<section class="panel schedule-panel"><div class="panel-head"><div class="panel-title">自动签到</div><button class="icon-button" data-action="settings" title="定时设置">${icon('settings')}</button></div><div class="schedule-main"><div class="schedule-status"><i></i>${s.scheduler_enabled?'调度器已启用':'调度器已暂停'}</div><div class="schedule-time">${n?timeLabel(n.next_run).replace(' 后',''):'—'}<small>${n?'':'未配置'}</small></div><div class="schedule-caption">${n?`${esc(n.name)} · ${providerName(n.provider)}`:'添加账号后自动安排下一次任务'}</div></div><div class="switch-row"><span>后台定时执行</span><button class="switch ${s.scheduler_enabled?'on':''}" data-action="toggle-scheduler" aria-label="切换自动签到" aria-pressed="${s.scheduler_enabled}"></button></div></section>`;}
function statusBadge(status){return `<span class="status-badge ${esc(status)}">${labels[status]||esc(status)}</span>`;}
function accountRows(accounts){
  if(!accounts.length)return `<tr><td colspan="7" class="empty-row"><div class="empty-state"><div class="empty-illustration">${icon('users')}</div><b>${state.query||state.filter!=='all'?'没有匹配的账号':'从这里，开始自动化每日签到'}</b><p>${state.query||state.filter!=='all'?'试试其他关键词或平台筛选':'账号凭据加密保存，仅用于本机签到'}</p>${state.query||state.filter!=='all'?'':`<button class="button primary small" data-action="add">${icon('plus')}添加第一个账号</button>`}</div></td></tr>`;
  return accounts.map(a=>`<tr><td><div class="account-name"><span class="provider-badge ${a.provider==='anyrouter'?'any':a.provider==='agentrouter'?'agent':'custom'}">${esc((allProviders().find(p=>p.id===a.provider)?.name||a.provider).slice(0,1))}</span><div>${esc(a.name)}<small>${providerName(a.provider)}</small></div></div></td><td>${a.status==='manual_required'?`<button class="status-badge manual_required status-link" data-action="account-log" data-id="${a.id}" title="点击查看原因与处理指引">${labels.manual_required}</button>`:statusBadge(a.status)}</td><td class="balance">${money(a.balance,a.currency)}</td><td>${timeLabel(a.last_run)}</td><td class="hide-medium">${a.enabled?timeLabel(a.next_run):'已停用自动签到'}</td><td class="hide-medium">${authLabel(a)}</td><td><div class="row-actions"><button class="icon-button" data-action="${['running','queued'].includes(a.status)?'stop-run':'run'}" data-id="${a.id}" title="${['running','queued'].includes(a.status)?'停止任务':a.status==='interrupted'||a.status==='failed'?'重新执行':'立即签到'}" aria-label="${['running','queued'].includes(a.status)?'停止任务':a.status==='interrupted'||a.status==='failed'?'重新执行':'立即签到'}">${icon(['running','queued'].includes(a.status)?'stop':'play')}</button>${a.auth_mode==='session'?`<button class="icon-button" data-action="relogin" data-id="${a.id}" title="重新授权登录">${icon('refresh')}</button>`:''}${assistedEligible(a)?`<button class="icon-button" data-action="assisted-checkin" data-id="${a.id}" title="打开签到页手动签到" aria-label="打开签到页手动签到">${icon('check')}</button>`:''}${isOAuth(a.login_via)?`<button class="icon-button" data-action="connect-platform" data-id="${a.id}" title="连接其他平台" aria-label="连接其他平台">${icon('plus')}</button>`:''}<button class="icon-button" data-action="edit" data-id="${a.id}" title="编辑账号">${icon('settings')}</button></div></td></tr>`).join('');
}
function accountsPanel(overview=false){
  let accounts=state.data.accounts;
  if(state.filter!=='all')accounts=accounts.filter(a=>a.provider===state.filter);
  if(state.query)accounts=accounts.filter(a=>a.name.toLowerCase().includes(state.query.toLowerCase()));
  const scrollable=overview&&accounts.length>5;
  return `<section class="panel accounts-panel"><div class="panel-head"><div><div class="panel-title">${overview?'我的账号':'账号管理'}</div><div class="panel-sub">${overview?'统一管理已适配平台的独立账号':'凭据加密保存，可随时更新'}</div></div><div class="accounts-head-actions">${overview?`<button class="panel-link" data-view="accounts">查看全部${icon('arrow')}</button>`:''}<button class="button secondary small" data-action="add">${icon('plus')}添加账号</button></div></div><div class="table-wrap${scrollable?' overview-accounts-scroll':''}"${overview?' id="overview-accounts"':''}${scrollable?' tabindex="0" role="region" aria-label="我的账号列表，可上下滚动"':''}><table class="account-table"><thead><tr><th>账号 / 平台</th><th>状态</th><th>当前余额</th><th>最近签到</th><th class="hide-medium">下次执行</th><th class="hide-medium">认证方式</th><th style="text-align:right">操作</th></tr></thead><tbody>${accountRows(accounts)}</tbody></table></div></section>`;
}
function recentRuns(limit=5){const runs=state.data.runs.slice(0,limit);return `<section class="panel"><div class="panel-head"><div class="panel-title">最近动态</div><button class="panel-link" data-view="logs">完整日志${icon('arrow')}</button></div>${runs.length?runs.map(r=>`<button class="recent-item" style="width:100%;background:none;border-left:0;border-right:0;border-bottom:0;text-align:left" data-action="log" data-id="${r.id}"><span class="provider-badge ${r.provider==='anyrouter'?'any':r.provider==='agentrouter'?'agent':'custom'}" style="width:27px;height:27px;font-size:14px">${esc((allProviders().find(p=>p.id===r.provider)?.name||r.provider).slice(0,1))}</span><div class="grow"><b style="font-weight:500;color:#64736a">${esc(r.account_name)}</b><small>${providerName(r.provider)} · ${triggerLabel(r.trigger)}</small></div>${statusBadge(r.status)}<time>${timeLabel(r.started_at)}</time>${icon('chevron')}</button>`).join(''):`<div class="empty-row"><div class="empty-state">${icon('list')}<b>还没有运行记录</b><p>每次执行都会留下可追溯的结果</p></div></div>`}</section>`;}
function referralBanner(){return `<section class="referral-banner"><div class="referral-banner-icon">${icon('gift')}</div><div class="referral-banner-text"><b>还没账号？通过专属链接注册，额外多得 <em>$50.00</em> 奖励额度</b><p>注册后把账号加进码粮，每日签到持续累积额度</p></div><div class="referral-banner-links"><a class="referral-link" href="https://agentrouter.org/register?aff=MBCp" target="_blank" rel="noopener">注册 AgentRouter${icon('arrow')}</a><a class="referral-link" href="https://anyrouter.top/register?aff=x73u" target="_blank" rel="noopener">注册 AnyRouter${icon('arrow')}</a></div></section>`;}
function overview(){return `${assistedBanner()}${referralBanner()}${currencyPicker()}${stats()}<div class="overview-grid">${chart()}${schedule()}</div>${accountsPanel(true)}<div class="recent-grid">${recentRuns()}</div>`;}
function accountsView(){return `<div class="toolbar"><div class="search">${icon('search')}<input id="account-search" value="${esc(state.query)}" placeholder="搜索账号名称…" aria-label="搜索账号"></div><div class="filter-group">${[['all','全部平台'],...providers().map(p=>[p.id,p.name]),...Array.from(new Set(state.data.accounts.map(a=>a.provider))).filter(id=>!providers().some(p=>p.id===id)).map(id=>[id,id])].map(([v,t])=>`<button class="filter ${state.filter===v?'active':''}" data-filter="${esc(v)}">${esc(t)}</button>`).join('')}</div></div>${assistedBanner()}<div class="view-panel">${accountsPanel()}</div>`;}
function logsView(){const runs=state.data.runs;return `<section class="panel"><div class="panel-head"><div><div class="panel-title">运行日志</div><div class="panel-sub">展示最近 100 条 · 原始凭据不会写入日志</div></div><button class="button secondary small" data-action="export">${icon('download')}导出 CSV</button></div><div class="table-wrap"><table class="account-table"><thead><tr><th>执行时间</th><th>账号 / 平台</th><th>触发方式</th><th>状态</th><th>额度变化</th><th>结果说明</th><th></th></tr></thead><tbody>${runs.length?runs.map(r=>`<tr><td style="white-space:nowrap">${timeLabel(r.started_at,true)}</td><td><div class="account-name">${esc(r.account_name)}<small>${providerName(r.provider)}</small></div></td><td>${triggerLabel(r.trigger,true)}</td><td>${statusBadge(r.status)}</td><td class="balance ${r.reward>0?'success-text':''}">${r.reward==null?'—':(r.reward>0?'+':'')+money(r.reward,r.currency)}</td><td class="log-message">${esc(r.message)}</td><td><button class="icon-button" data-action="log" data-id="${r.id}">${icon('chevron')}</button></td></tr>`).join(''):`<tr><td colspan="7" class="empty-row"><div class="empty-state">${icon('list')}<b>日志还是空的</b><p>点击「立即签到全部」或单账号的播放按钮开始</p></div></td></tr>`}</tbody></table></div></section>`;}
function render(){
  if(!state.data)return;
  const previousAccounts=$('#overview-accounts');
  const accountScroll=previousAccounts?{top:previousAccounts.scrollTop,left:previousAccounts.scrollLeft,focused:document.activeElement===previousAccounts}:null;
  const version=state.data.engine?.version;$('#app-version').textContent=version?`v${String(version).replace(/^v/,'')}`:'—';$('#provider-links').innerHTML=providers().filter(p=>!p.custom).map(p=>`<div><span class="mini-provider ${p.id==='anyrouter'?'any':'agent'}">${esc(p.name.slice(0,1))}</span>${esc(p.name)}</div>`).join('');const titles={sites:['站点管理','你的站点，<span>自由连接。</span>','保留两个内置站点，按需添加兼容 New API 的自定义站点。'],overview:['概览','为代码添粮，<span>让灵感续航。</span>','码粮集中管理已适配平台的签到、额度与运行记录。'],accounts:['账号管理','账号在手，<span>井然有序。</span>','集中管理各平台的独立账号、认证方式与签到状态。'],logs:['运行日志','每一次执行，<span>都有迹可循。</span>','查看真实站点响应、额度变化与需要人工处理的情况。']};const t=titles[state.view];$('#crumb').textContent=t[0];$('#page-title').innerHTML=t[1];$('#page-description').textContent=t[2];$('#nav-count').textContent=state.data.accounts.length;$$('.nav-item[data-view]').forEach(el=>el.classList.toggle('active',el.dataset.view===state.view));$('#app').innerHTML=state.view==='overview'?overview():state.view==='accounts'?accountsView():state.view==='sites'?sitesView():logsView();
  // Bootstrap refreshes replace the DOM; keep the account list at the user's position.
  const currentAccounts=$('#overview-accounts');
  if(currentAccounts&&accountScroll){
    currentAccounts.scrollTop=accountScroll.top;
    currentAccounts.scrollLeft=accountScroll.left;
    if(accountScroll.focused&&currentAccounts.hasAttribute('tabindex'))currentAccounts.focus({preventScroll:true});
  }
}
function modal(content){$('#modal-content').innerHTML=content;$('#modal-content').dataset.kind='';$('#modal').showModal();}
function showRunDetail(r){modal(`<div class="modal-head"><div><h2>${esc(r.account_name)}</h2><p>${providerName(r.provider)} · ${timeLabel(r.started_at,true)}</p></div><button class="icon-button" data-action="close">${icon('x')}</button></div><div class="log-detail">status: ${labels[r.status]||r.status}<br>trigger: ${r.trigger}<br>before: ${money(r.before_balance,r.currency)}<br>after: ${money(r.after_balance,r.currency)}<br>observed_change: ${r.reward==null?'unverified':money(r.reward,r.currency)}<br>duration: ${r.duration_ms||0} ms<br><br>${esc(r.message)}</div><div class="modal-actions"><button class="button primary" data-action="close">知道了</button></div>`);}
function showAccountStatus(account){
  const run=state.data.runs.find(r=>r.account_id===account.id);
  if(run){showRunDetail(run);return;}
  modal(`<div class="modal-head"><div><h2>${esc(account.name)}</h2><p>${providerName(account.provider)} · ${labels[account.status]||esc(account.status)}</p></div><button class="icon-button" data-action="close">${icon('x')}</button></div><div class="log-detail">${esc(account.last_message||'暂无更多运行信息，可尝试立即签到。')}</div><div class="modal-actions">${account.auth_mode==='session'?`<button class="button secondary" data-action="relogin" data-id="${account.id}">重新授权登录</button>`:''}${assistedEligible(account)?`<button class="button secondary" data-action="assisted-checkin" data-id="${account.id}">打开签到页手动签到</button>`:''}<button class="button primary" data-action="close">知道了</button></div>`);
}
function stopLoginPoll(){clearTimeout(loginPoll);loginPoll=null;}
// Human-completed check-in for sites that require a human verification (e.g. Turnstile).
const assistedEligible = a => !!a && a.auth_mode==='session' && !!allProviders().find(p=>p.id===a.provider)?.custom;
const assistedPending = () => (state.data?.accounts||[]).filter(a=>a.assisted_pending&&assistedEligible(a));
const siteLabel = a => `${allProviders().find(p=>p.id===a.provider)?.name||a.provider} · ${a.name}`;
function assistedBanner(){
  const list=assistedPending();if(!list.length)return '';
  return `<section class="notice assisted-banner" role="status">${icon('info')}<div class="grow"><b>今日有 ${list.length} 个站点需要手动签到</b><p>${list.map(a=>esc(siteLabel(a))).join('、')}：签到需要人机验证，后台无法自动完成。</p></div><button class="button primary small" data-action="assisted-queue">开始依次签到</button></section>`;
}
function noticeNewPending(){
  state.seenPending=state.seenPending||new Set();
  const fresh=assistedPending().filter(a=>!state.seenPending.has(a.id));
  fresh.forEach(a=>state.seenPending.add(a.id));
  if(fresh.length&&!state.assisted)toast(`${fresh.map(siteLabel).join('、')} 需要手动签到，可点击「开始依次签到」。`);
}
function startAssistedQueue(ids){
  if(state.assisted&&!state.assisted.allDone)return;
  const items=ids.map(id=>{const a=state.data.accounts.find(x=>x.id===id);return {accountId:id,label:a?siteLabel(a):String(id),status:'pending',message:'等待'};});
  if(!items.length)return;
  state.assisted={items,index:0,id:null,message:'正在打开站点签到页…',canResume:false,allDone:false};
  void runAssistedItem(state.assisted);
}
async function runAssistedItem(s){
  if(state.assisted!==s)return;
  const item=s.items[s.index];
  item.status='running';s.id=null;s.canResume=false;s.message='正在打开站点签到页…';renderAssisted();
  try{
    const res=await api(`/api/accounts/${item.accountId}/assisted-checkin`,{method:'POST',body:{}});
    if(state.assisted!==s){void api(`/api/login/${encodeURIComponent(res.id)}/cancel`,{method:'POST',body:{}}).catch(()=>{});return;}
    s.id=res.id;void pollAssisted(s,res.id);
  }catch(error){item.status='failed';item.message=error.message;finishAssistedItem(s);}
}
function finishAssistedItem(s){
  if(state.assisted!==s)return;
  s.id=null;s.canResume=false;
  if(s.index+1<s.items.length){s.index++;renderAssisted();loginPoll=setTimeout(()=>runAssistedItem(s),800);}
  else{s.allDone=true;renderAssisted();void refresh(true);}
}
function renderAssisted(){
  const s=state.assisted;if(!s)return;
  const multi=s.items.length>1,item=s.items[s.index];
  const names={pending:'等待',running:'进行中',success:'已签到',synced:'已同步',failed:'未完成',cancelled:'已跳过'};
  const cls={success:'success',synced:'success',failed:'error',cancelled:'skipped'};
  const gained=s.items.filter(e=>e.status==='success').length;
  const head=s.allDone?(multi?`${gained} / ${s.items.length} 个站点余额已增加；其余请查看各站说明。`:'本次手动签到已结束。')
    :multi?`当前 ${s.index+1} / ${s.items.length} · ${esc(item.label)}`:'验证与签到由你在浏览器中完成，程序只核对余额并记录结果。';
  const body=multi?`<ol class="platform-progress" aria-live="polite">${s.items.map((e,i)=>`<li class="${cls[e.status]||''} ${i===s.index&&!s.allDone?'current':''}"><div><b>${esc(e.label)}</b><span>${names[e.status]||esc(e.status)}</span></div><p>${esc(i===s.index&&!s.allDone?s.message:e.message)}</p></li>`).join('')}</ol>`
    :`<div class="log-detail" aria-live="polite">${esc(s.allDone?item.message:s.message)}</div>`;
  modal(`<div class="modal-head"><div><h2>${multi?'依次手动签到':'手动协助签到'}</h2><p>${head}</p></div><button class="icon-button" data-action="close" aria-label="关闭">${icon('x')}</button></div>
    ${body}
    ${s.allDone?'':`<div class="notice">${icon('info')}程序不会点击签到按钮或处理人机验证；每个站点会单独打开一个 Chrome 窗口，核对后自动进入下一个。关闭此窗口会停止剩余站点。</div>`}
    <div class="modal-actions">${s.allDone?'<button class="button primary" data-action="close">完成</button>':`<button class="button secondary" data-action="assisted-cancel">${multi?'取消全部':'取消'}</button>${multi&&s.id?'<button class="button secondary" data-action="assisted-skip">跳过此站点</button>':''}${s.canResume?'<button class="button primary" data-action="assisted-resume">我已签到，核对结果</button>':''}`}</div>`);
}
async function pollAssisted(s,id){
  if(state.assisted!==s||s.id!==id)return;
  try{
    const r=await api(`/api/login/${encodeURIComponent(id)}`);
    if(state.assisted!==s||s.id!==id)return;
    s.message=r.message||s.message;s.canResume=!!r.verification_paused;
    if(!['starting','waiting','verifying'].includes(r.status)){
      const item=s.items[s.index];item.message=s.message;
      item.status=r.result==='success'?'success':r.result==='synced'?'synced':r.status==='cancelled'?'cancelled':'failed';
      finishAssistedItem(s);return;
    }
    renderAssisted();
  }catch(error){if(state.assisted!==s||s.id!==id)return;s.message=`查询失败：${error.message}，正在重试…`;renderAssisted();}
  loginPoll=setTimeout(()=>pollAssisted(s,id),1000);
}
function closeModal(){
  if(typeof cancelSiteProbe==='function')cancelSiteProbe($('#provider-form'));
  stopLoginPoll();
  const assisted=state.assisted;state.assisted=null;
  if(assisted&&!assisted.allDone&&assisted.id)void api(`/api/login/${encodeURIComponent(assisted.id)}/cancel`,{method:'POST',body:{}}).then(()=>refresh(true)).catch(()=>{});
  const queue=state.loginQueue;
  if(queue){
    queue.stopped=true;
    if(queue.session)void cancelLoginSession(queue,queue.session);
    closeLoginBatch(queue);
  }
  state.loginSession=null;
  $('#modal').close();
  state.editing=null;
  state.connecting=null;
  state.targetProvider=null;
}
function methodName(method){return {github:'GitHub',linuxdo:'LinuxDO',manual:'浏览器手动登录',password:'账号密码',session:'Session'}[method]||method;}
function accountMethod(account){return account.auth_mode==='password'?'password':(['github','linuxdo','manual'].includes(account.login_via)?account.login_via:'session');}
function eligibleProviders(){return providers().filter(p=>(!state.targetProvider||p.id===state.targetProvider)&&(p.login_methods||[]).includes(state.loginMethod)&&p.id!==state.connecting?.provider);}
function accountModal(account=null,connecting=null,targetProvider=null){
  if(state.loginQueue&&!state.loginQueue.stopped&&!state.loginQueue.done)return;
  state.loginQueue=null;
  state.editing=account;
  state.connecting=connecting;
  state.targetProvider=targetProvider;
  state.reauth=false;
  state.loginMethod=account?accountMethod(account):connecting?connecting.login_via:providers().find(p=>p.id===targetProvider)?.custom?'manual':'github';
  state.selectedProviders=targetProvider?[targetProvider]:[];
  modal(`<div class="modal-head"><div><h2>${account?'编辑账号':connecting?'连接其他平台':'添加账号'}</h2><p>${account?'平台不可修改；连接其他平台需要独立授权。':connecting?`沿用「${esc(connecting.name)}」的身份方式，不复制原平台 Cookie${connecting.login_via==='linuxdo'?'；如已保存其 LinuxDO 登录，将直接带入，无需重新登录 LinuxDO':''}。`:'先选择登录方式，再选择要独立连接的平台。'}</p></div><button class="icon-button" data-action="close" aria-label="关闭">${icon('x')}</button></div>
  <form id="account-form" novalidate>
    <div class="form-errors-summary" role="alert" hidden></div>
    <div class="field"><label>账号备注</label><input name="name" required maxlength="40" value="${esc((account||connecting)?.name||'')}" placeholder="例如：我的主账号"></div>
    <div class="field"><label>1 · 登录方式</label>
      <div class="login-methods">
        <button type="button" class="login-method" data-method="github">${icon('github','brand-icon')}<span>使用 GitHub 继续</span></button>
        <button type="button" class="login-method" data-method="linuxdo">${icon('linuxdo','brand-icon')}<span>使用 LinuxDO 继续</span></button>
      </div>
      <div class="login-or"><span>或使用其他方式</span></div>
      <div class="segmented"><button type="button" data-method="password">账号密码</button><button type="button" data-method="session">Session Cookie</button><button type="button" data-method="manual">浏览器手动登录</button></div>
    </div>
    <div id="platform-picker"></div>
    <div class="field"><label>执行间隔</label><select name="interval_hours">${[3,6,12,24].map(h=>`<option value="${h}" ${((account||connecting)?.interval_hours||6)===h?'selected':''}>每 ${h} 小时</option>`).join('')}</select></div>
    ${proxyFields(account?.proxy)}
    <div id="credentials"></div>
    <div class="notice">${icon('shield')}每个平台分别授权，Cookie 在本机加密保存。AgentRouter 同时保存该账号的授权会话，用于后台签到；不会收集 GitHub / LinuxDO 密码。</div>
    <div class="modal-actions">${account?`<button type="button" class="button ghost danger" data-action="delete" data-id="${account.id}" style="margin-right:auto">删除账号</button>`:''}<button type="button" class="button secondary" data-action="close">取消</button><button class="button primary" type="submit" id="account-submit"></button></div>
  </form>`);
  syncMethod();
  syncProxy();
}
function proxyFields(proxy={mode:'default'}){
  return `<section class="proxy-settings" aria-label="账号网络代理">
    <div class="field"><label for="proxy-mode">网络代理 <span class="field-optional">仅用于此账号</span></label>
      <select id="proxy-mode" name="proxy_mode"><option value="default" ${proxy.mode==='default'?'selected':''}>默认网络</option><option value="direct" ${proxy.mode==='direct'?'selected':''}>直连 · 不使用代理</option><option value="custom" ${proxy.mode==='custom'?'selected':''}>自定义代理</option></select>
      <p id="proxy-hint" class="field-help"></p></div>
    <div id="proxy-custom" hidden>
      <div class="field"><label for="proxy-server">代理地址</label><input id="proxy-server" name="proxy_server" maxlength="2048" value="${esc(proxy.server||'')}" placeholder="http://127.0.0.1:7890" autocomplete="off" spellcheck="false"><small>支持 HTTP、HTTPS、SOCKS5，请填写协议、主机与端口。</small></div>
      <label class="proxy-auth-toggle"><input type="checkbox" name="proxy_auth" ${proxy.has_auth?'checked':''}>代理需要用户名和密码</label>
      <div id="proxy-auth-fields" class="form-grid" hidden>
        <div class="field"><label for="proxy-username">代理用户名</label><input id="proxy-username" name="proxy_username" maxlength="300" autocomplete="off"></div>
        <div class="field"><label for="proxy-password">代理密码</label><input id="proxy-password" name="proxy_password" type="password" maxlength="1000" autocomplete="new-password"></div>
      </div>
      <p class="field-help">授权登录、余额查询和签到共用此代理。切换网络出口后，网站可能要求重新授权。SOCKS5 仅支持无认证连接。</p>
    </div>
  </section>`;
}
function syncProxy(){
  const mode=$('[name="proxy_mode"]');if(!mode)return;
  const custom=mode.value==='custom',server=$('[name="proxy_server"]'),auth=$('[name="proxy_auth"]');
  $('#proxy-custom').hidden=!custom;server.disabled=!custom;server.required=custom;auth.disabled=!custom;
  const authenticated=custom&&auth.checked;
  $('#proxy-auth-fields').hidden=!authenticated;
  const saved=state.editing?.proxy;
  const keep=!!saved?.has_auth&&server.value.trim().replace(/\/$/,'')===saved.server;
  for(const key of ['username','password']){
    const input=$(`[name="proxy_${key}"]`);input.disabled=!authenticated;input.required=authenticated&&!keep;
    input.placeholder=keep?'已加密保存，留空保留':key==='username'?'填写代理用户名':'填写代理密码';
  }
  $('#proxy-hint').textContent=custom?'认证信息仅在本机加密保存。':mode.value==='direct'?'此账号的授权与签到直接连接网站。':'沿用平台原有网络设置；未配置环境代理时直接连接。';
}
function proxyPayload(form){
  const data=Object.fromEntries(new FormData(form));
  if(data.proxy_mode!=='custom')return {mode:data.proxy_mode||'default'};
  const proxy={mode:'custom',server:(data.proxy_server||'').trim(),authenticate:!!data.proxy_auth};
  if(proxy.authenticate){
    if(data.proxy_username)proxy.username=data.proxy_username;
    if(data.proxy_password)proxy.password=data.proxy_password;
  }
  return proxy;
}
function platformPicker(){
  const target=$('#platform-picker');if(!target)return;
  const eligible=eligibleProviders();
  if(state.editing||state.targetProvider){
    const targetId=state.editing?.provider||state.targetProvider;
    state.selectedProviders=[targetId];
    target.innerHTML=`<div class="field"><label>2 · 所属平台（已固定）</label><select name="provider" disabled><option value="${esc(targetId)}">${providerName(targetId)}</option></select><p class="field-help">当前正在为此站点添加或编辑账号，切换登录方式不会更换站点。</p></div>`;
  }else{
    const valid=state.selectedProviders.filter(id=>eligible.some(p=>p.id===id));
    state.selectedProviders=valid.length?valid:[eligible.find(p=>p.id==='anyrouter')?.id||eligible[0]?.id].filter(Boolean);
    if(!isOAuth(state.loginMethod))state.selectedProviders=state.selectedProviders.slice(0,1);
    const multiple=isOAuth(state.loginMethod);
    target.innerHTML=`<div class="field"><div class="platform-heading"><label>2 · ${multiple?'选择平台（可多选）':'选择平台'}</label>${multiple&&eligible.length?'<button type="button" class="panel-link" data-action="select-all-platforms">选择全部适配平台</button>':''}</div>${multiple?`<div class="platform-options">${eligible.map(p=>`<label class="platform-option"><input type="checkbox" name="providers" value="${esc(p.id)}" ${state.selectedProviders.includes(p.id)?'checked':''}><span><b>${esc(p.name)}</b><small>${p.custom?'自定义 · 兼容性待验证':'已适配 · 登录时检测入口'}</small></span></label>`).join('')}</div>`:`<select name="provider">${eligible.map(p=>`<option value="${esc(p.id)}" ${state.selectedProviders.includes(p.id)?'selected':''}>${esc(p.name)}</option>`).join('')}</select>`}${eligible.length?`<p class="field-help">${multiple?'同一个身份可以连接多个平台，但必须逐个平台完成授权。已适配不代表当前站点已提供对应入口。':'此登录方式一次仅连接一个平台。'}</p>`:'<p class="field-help">当前没有适配此登录方式的可选平台。</p>'}</div>`;
  }
  updateAccountSubmit();
  if($('#account-form')?.dataset.validationAttempted)validateAccountForm($('#account-form'),false);
}
function updateAccountSubmit(){
  syncCredentialLabels();
  const submit=$('#account-submit');if(!submit)return;
  const browser=isBrowser(state.loginMethod);
  submit.disabled=state.busy||(!state.editing&&!eligibleProviders().length);
  submit.textContent=browser?(state.editing?(state.reauth?'重新授权并保存':'保存修改'):`${isOAuth(state.loginMethod)?'开始逐平台授权':'打开登录窗口'}${isOAuth(state.loginMethod)?`（${state.selectedProviders.length}）`:''}`):(state.editing?'保存修改':'添加账号');
}
function syncMethod(){
  $$('[data-method]').forEach(b=>{
    b.classList.toggle('active',b.dataset.method===state.loginMethod);
    const candidates=providers().filter(p=>state.editing?p.id===state.editing.provider:state.targetProvider?p.id===state.targetProvider:p.id!==state.connecting?.provider);
    b.disabled=(!!state.connecting&&b.dataset.method!==state.connecting.login_via)||!candidates.some(p=>(p.login_methods||[]).includes(b.dataset.method));
  });
  platformPicker();
  credentialFields(state.loginMethod,!!state.editing);
  syncCredentialLabels();
  if($('#account-form')?.dataset.validationAttempted)validateAccountForm($('#account-form'),false);
}
function credentialFields(method,editing=false){
  const f=$('#credentials');if(!f)return;
  if(isBrowser(method)){
    const label=methodName(method);
    f.innerHTML=`<div class="auth-hint">${icon(isOAuth(method)?method:'users','brand-icon')}<div><b>${isOAuth(method)?`使用 ${label} 授权登录`:'在浏览器中手动登录'}</b><p>${isOAuth(method)?'按所选平台依次打开独立授权窗口，不共享日常浏览器的登录状态；请在本次窗口内登录并授权，每个平台经后端确认成功后才会保存。':'在当前平台的浏览器窗口中登录，完成后校验并保存为浏览器登录账号。'}</p></div></div>${isOAuth(method)?`<div class="notice">${icon('info')}无需先在日常浏览器登录 ${label}；请在授权窗口完成登录及网站验证。AnyRouter 会在入口未显示时尝试站内「注册 → 登录」导航，不会提交注册信息；仍未找到时可重试或跳过。</div>`:''}`;
    return;
  }
  const preserve=editing&&accountMethod(state.editing)===method;
  if(method==='password'){
    f.innerHTML=`<div class="field"><label id="credential-login-label">登录邮箱</label><input name="email" type="email" maxlength="200" placeholder="${preserve?'留空则保留原邮箱':'name@example.com'}" ${preserve?'':'required'} autocomplete="username"></div><div class="field"><label>登录密码</label><input name="password" type="password" maxlength="300" placeholder="${preserve?'留空则保留原密码':'输入此平台的登录密码'}" ${preserve?'':'required'} autocomplete="new-password"></div><div class="notice">${icon('info')}切换为账号密码需要填写新凭据；这里不收集 OAuth 身份提供方密码。</div>`;
    return;
  }
  f.innerHTML=`<div class="field"><label id="credential-session-label">Session Cookie</label><input name="session" type="password" maxlength="32000" placeholder="${preserve?'留空则保留原 Session':'仅填写当前平台 session 的值'}" ${preserve?'':'required'} autocomplete="off"></div><div class="field"><label id="credential-user-label">API User</label><input name="api_user" ${preserve?'':'required'} maxlength="100" placeholder="${preserve?'留空则保留原值':'当前站点用户标识请求头的值'}"></div><div class="notice">${icon('info')}切换为 Session 需要填写此平台的新凭据，不会复用其他认证方式或其他平台的 Cookie。</div>`;
}
function syncCredentialLabels(){
  const provider=providers().find(p=>p.id===(state.editing?.provider||state.selectedProviders[0]));
  const sub2api=provider?.template?.startsWith('sub2api');
  const login=$('[name="email"]');
  if(login){
    login.type=provider?.custom&&!sub2api?'text':'email';
    if(!state.editing)login.placeholder=provider?.custom&&!sub2api?'用户名或邮箱':'name@example.com';
    const label=$('#credential-login-label');
    if(label)label.textContent=provider?.custom&&!sub2api?'用户名或邮箱':'登录邮箱';
  }
  const method=$('[data-method="session"]');if(method)method.textContent=sub2api?'登录 Token':'Session Cookie';
  const userLabel=$('#credential-user-label');if(userLabel)userLabel.textContent=sub2api?'站内用户 ID':'API User';
  const user=$('[name="api_user"]');if(user&&!state.editing)user.placeholder=sub2api?'本站用户信息接口返回的用户 ID':'当前站点用户标识请求头的值';
  const label=$('#credential-session-label');
  if(label)label.textContent=sub2api?'登录 Token（不是 API Key）':provider?.id==='anyrouter'?'Session Cookie（new_api_refresh=值）':'Session Cookie';
  const session=$('[name="session"]');
  if(session&&!state.editing)session.placeholder=sub2api?'本站 localStorage 中 auth_token 的值':provider?.id==='anyrouter'?'new_api_refresh=…':'仅填写当前平台 session 的值';
}
function settingsModal(){const s=state.data.settings;modal(`<div class="modal-head"><div><h2>定时设置</h2><p>任务由本地后台执行，关闭此页面不会中断。</p></div><button class="icon-button" data-action="close">${icon('x')}</button></div><form id="settings-form"><div class="settings-line"><div><b>启用自动签到</b><p>仅为已启用的账号安排定时任务</p></div><button type="button" class="switch ${s.scheduler_enabled?'on':''}" data-action="modal-switch"></button></div><div class="settings-line"><div><b>统一执行间隔</b><p>保存后将应用到所有账号</p></div><select name="interval_hours">${[3,6,12,24].map(h=>`<option value="${h}" ${s.interval_hours===h?'selected':''}>每 ${h} 小时</option>`).join('')}</select></div><input type="hidden" name="scheduler_enabled" value="${s.scheduler_enabled}"><div class="notice" style="margin-top:20px">${icon('info')}电脑关机、休眠或退出后台后无法执行；恢复运行时会补做一次到期任务。站点可能尚未到领取时间，此时会记录为「已签到」。</div><div class="modal-actions"><button type="button" class="button secondary" data-action="close">取消</button><button class="button primary" type="submit">保存设置</button></div></form>`);}
async function checkUpdate(manual=false){
  try{
    const res=await fetch('/api/update/check');
    if(!res.ok){let msg='检查更新失败，请稍后重试';try{msg=(await res.json()).detail||msg;}catch{}if(manual)toast(msg);return;}
    const info=await res.json();state.update=info;
    const badge=$('#update-badge');
    if(info.has_update){
      badge.hidden=false;badge.textContent=`新版本 v${info.latest}`;
      if(manual||state.updateDismissed!==info.latest)showUpdateModal();
    }else{
      badge.hidden=true;
      if(manual)toast(`已是最新版本 v${info.current}`);
    }
  }catch{if(manual)toast('无法连接本地服务，检查更新未完成');}
}
function showUpdateModal(){
  const u=state.update;if(!u||!u.has_update)return;
  modal(`<div class="modal-head"><div><h2>发现新版本 v${esc(u.latest)}</h2><p>当前版本 v${esc(u.current)}${u.installable?'，可自动下载安装，完成后自动重启。':'，请前往发布页下载安装。'}</p></div><button class="icon-button" data-action="dismiss-update" aria-label="关闭">${icon('x')}</button></div>
  ${u.notes?`<div class="log-detail update-notes">${esc(u.notes)}</div>`:''}
  <div class="notice">${icon('info')}${u.installable?'更新会替换本机应用并自动重启；账号数据保存在独立的数据目录，不受影响。':'自动更新仅支持 macOS 安装版，其他环境请到发布页手动下载安装。'}</div>
  <div class="modal-actions"><button class="button secondary" data-action="dismiss-update">稍后</button>${u.installable?`<button class="button primary" data-action="start-update">${icon('download')}立即更新</button>`:`<a class="button primary" href="${esc(u.release_url)}" target="_blank" rel="noopener">前往下载</a>`}</div>`);
  $('#modal-content').dataset.kind='update';
}
function renderUpdateProgress(p){
  const mb=n=>(n/1048576).toFixed(1);
  const body=p.phase==='downloading'?`<div class="update-progress"><div class="update-progress-bar" style="width:${p.percent||0}%"></div></div><p class="field-help">正在下载 v${esc(p.version||'')}… ${p.percent||0}%${p.total?` · ${mb(p.received)} / ${mb(p.total)} MB`:''}</p>`
    :p.phase==='installing'?`<p class="field-help update-installing"><i class="inline-spinner"></i>${esc(p.message||'正在安装新版本…')}</p>`
    :p.phase==='restarting'?`<p class="field-help">${esc(p.message||'安装完成，应用即将重启。')}</p>`
    :`<div class="notice">${icon('info')}${esc(p.message||'更新未完成，请稍后重试。')}</div>`;
  modal(`<div class="modal-head"><div><h2>正在更新</h2><p>${p.phase==='error'?'本次更新未成功，可重试或稍后再试。':'更新期间请勿关闭应用。'}</p></div></div>${body}${p.phase==='error'?`<div class="modal-actions"><button class="button secondary" data-action="close">关闭</button><button class="button primary" data-action="start-update">重试</button></div>`:''}`);
  $('#modal-content').dataset.kind='update';
}
async function pollUpdate(){
  if(!state.updating)return;
  try{
    const p=await api('/api/update/progress');
    if($('#modal').open&&$('#modal-content').dataset.kind==='update')renderUpdateProgress(p);
    if(p.phase==='error'){state.updating=false;toast(p.message||'更新未完成');return;}
    if(p.phase==='restarting'){state.updating=false;return;}
  }catch{}
  updatePoll=setTimeout(pollUpdate,700);
}
function validateAccountForm(form,focus=true){
  form.dataset.validationAttempted='true';
  $$('.field-error',form).forEach(el=>el.remove());
  $$('.field-invalid',form).forEach(el=>el.classList.remove('field-invalid'));
  $$('[aria-invalid]',form).forEach(el=>{el.removeAttribute('aria-invalid');el.removeAttribute('aria-describedby');});
  const names={name:'账号备注',email:'登录账号或邮箱',password:'登录密码',session:'Session Cookie',api_user:'API User',
    proxy_server:'代理地址',proxy_username:'代理用户名',proxy_password:'代理密码'};
  const errors=[];
  for(const input of $$('input,select',form)){
    if(!input.willValidate||input.type==='checkbox'||input.type==='hidden')continue;
    const label=names[input.name]||'此项';
    if(input.required&&!input.value.trim())errors.push([input,`请填写${label}`]);
    else if(input.validity.typeMismatch)errors.push([input,`请输入有效的${label}`]);
    else if(!input.validity.valid)errors.push([input,`请检查${label}的格式或范围`]);
  }
  const mode=$('[name="proxy_mode"]',form),server=$('[name="proxy_server"]',form);
  if(mode?.value==='custom'&&server.value.trim()){
    const address=server.value.trim();
    const match=address.match(/^(https?|socks5):\/\/(?:\[[0-9a-f:]+\]|[^/?#:@\\\s]+):(\d+)\/?$/i);
    if(!match||Number(match[2])<1||Number(match[2])>65535){
      if(!errors.some(([input])=>input===server))errors.push([server,'请填写有效代理地址，如 http://127.0.0.1:7890；认证信息请单独填写']);
    }else if(match[1].toLowerCase()==='socks5'&&$('[name="proxy_auth"]',form).checked){
      errors.push([$('[name="proxy_auth"]',form),'SOCKS5 仅支持无认证；需要用户名密码时请选择 HTTP/HTTPS 代理']);
    }
  }
  if(!state.selectedProviders.length){
    const target=$('[name="providers"],[name="provider"]',form)||$('#platform-picker');
    errors.push([target,'请至少选择一个授权平台']);
  }
  errors.sort((a,b)=>a[0]===b[0]?0:(a[0].compareDocumentPosition(b[0])&Node.DOCUMENT_POSITION_FOLLOWING?-1:1));
  for(const [input,message] of errors){
    const parent=input.closest('.proxy-auth-toggle')||input.closest('.field')||input;
    parent.classList.add('field-invalid');
    const id=`field-error-${input.name||'platform'}`;
    const help=document.createElement('p');help.className='field-error';help.id=id;help.textContent=message;
    parent.appendChild(help);input.setAttribute('aria-invalid','true');input.setAttribute('aria-describedby',id);
  }
  const summary=$('.form-errors-summary',form);
  summary.hidden=!errors.length;summary.textContent=errors.length?`请完善标红的 ${errors.length} 项信息后继续。`:'';
  if(focus&&errors.length){
    const first=errors[0][0];first.scrollIntoView({block:'center',behavior:'instant'});first.focus({preventScroll:true});
  }
  return !errors.length;
}
async function saveAccount(form){
  if(state.busy)return;
  state.busy=true;
  try{
    if(!validateAccountForm(form))return;
    const data=Object.fromEntries(new FormData(form));
    const method=state.loginMethod,editing=state.editing;
    const name=(data.name||'').trim();
    if(!name)throw new Error('请先填写账号备注');
    const selected=editing?[editing.provider]:state.selectedProviders;
    if(!selected.length)throw new Error('请至少选择一个平台');
    if(isBrowser(method)&&(!editing||state.reauth)){
      return launchLogin({method,interval_hours:Number(data.interval_hours),name,account_id:editing?.id||null,proxy:proxyPayload(form),...(state.connecting&&method==='linuxdo'?{identity_account_id:state.connecting.id}:{})},selected);
    }
    const mode=method==='password'?'password':'session';
    const body={name,provider:editing?.provider||selected[0],auth_mode:mode,interval_hours:Number(data.interval_hours),enabled:editing?editing.enabled:true};
    body.proxy=proxyPayload(form);
    if(!isBrowser(method))body.login_via=method;
    for(const k of ['password','session','api_user','email'])if(data[k])body[k]=data[k];
    await api(editing?`/api/accounts/${editing.id}`:'/api/accounts',{method:editing?'PUT':'POST',body});
    closeModal();toast(editing?'账号已更新':'账号已添加，可点击播放按钮进行首次签到');await refresh(true);
  }finally{state.busy=false;updateAccountSubmit();}
}
function queueActive(queue){return !!queue&&state.loginQueue===queue&&!queue.stopped&&!queue.done;}
function closeLoginBatch(queue){
  if(!queue?.batchId||queue.batchClosed)return;
  queue.batchClosed=true;
  void api(`/api/login/batch/${encodeURIComponent(queue.batchId)}/close`,{method:'POST',body:{}}).catch(()=>{});
}
function launchLogin(options,selected=[options.provider]){
  if(state.loginQueue&&!state.loginQueue.stopped&&!state.loginQueue.done)return;
  const batchId=options.method==='linuxdo'&&selected.length>1?(crypto.randomUUID?crypto.randomUUID().replace(/-/g,''):`b${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`):null;
  const queue={options,batchId,batchClosed:false,items:selected.map(provider=>({provider,status:'pending',message:'等待授权'})),index:0,session:null,stopped:false,done:false,starting:false,polling:false,cancelling:false};
  state.loginQueue=queue;
  void startQueueItem(queue);
}
function renderLoginQueue(queue){
  if(state.loginQueue!==queue||queue.stopped)return;
  const item=queue.items[queue.index];
  const finished=queue.items.filter(i=>i.status==='success').length;
  modal(`<div class="modal-head"><div><h2>${queue.done?'授权结果':`${methodName(queue.options.method)} · 逐平台授权`}</h2><p>${queue.done?`${finished} / ${queue.items.length} 个平台已独立保存`:`当前 ${queue.index+1} / ${queue.items.length} · ${providerName(item.provider)}`}；已完成的账号会保留。</p></div><button class="icon-button" data-action="close" aria-label="关闭">${icon('x')}</button></div>
    <ol class="platform-progress" aria-live="polite">${queue.items.map((entry,index)=>`<li class="${esc(entry.status)} ${index===queue.index&&!queue.done?'current':''}"><div><b>${providerName(entry.provider)}</b><span>${queueStatusLabel(queue,entry,index)}</span></div><p>${esc(entry.message)}</p></li>`).join('')}</ol>
    ${!queue.done?`<div class="notice">${icon('info')}${queue.batchId?'同一账号仅需在第一个平台完成一次 LinuxDO 登录与真人验证，后续平台会自动复用该登录继续授权；部分平台仍可能需要你手动确认一次授权同意页。':'每个平台分别在浏览器中授权。'}入口不可用时可跳过；取消或关闭会停止整个队列，不撤销已保存账号。</div>`:''}
    <div class="modal-actions">${queue.done?'<button class="button primary" data-action="close">完成</button>':`<button class="button secondary" data-action="cancel-login">取消全部</button>${item.status==='error'?'<button class="button secondary" data-action="skip-login">跳过此平台</button><button class="button primary" data-action="retry-login">重试此平台</button>':''}${item.status==='oauth_home'&&item.canContinueOAuth?'<button class="button primary" data-action="continue-oauth">继续原站点授权</button>':''}${item.status==='native'&&item.canResume?'<button class="button primary" data-action="resume-login">已完成登录，检测并保存</button>':''}${item.status==='blocked'?'<button class="button primary" data-action="resume-login">我已处理，重新校验</button>':''}${item.status==='detecting'&&item.canResume?'<button class="button secondary" data-action="resume-login">立即检测</button>':''}${item.status==='network'?'<button class="button primary" data-action="retry-poll">重试查询当前授权</button>':''}${item.status==='unknown'?'<span class="field-help">为避免重复账号，不自动重新发起授权。</span>':''}`}</div>`);
}
function queueStatusLabel(queue,entry,index){
  const statuses={oauth_home:'等待继续授权',oauth_returning:'正在返回原站点',pending:'等待',starting:'正在发起',waiting:'等待授权',
    native:entry.reused?'已复用 LinuxDO 登录 · 等待授权':'等待 Chrome 登录',
    detecting:'等待验证 · 自动检测',blocked:'等待人工处理',success:'已保存',error:'未完成',network:'连接中断',unknown:'结果待确认',skipped:'已跳过'};
  return statuses[entry.status]||esc(entry.status);
}
async function startQueueItem(queue){
  if(!queueActive(queue)||queue.starting)return;
  const item=queue.items[queue.index];
  queue.starting=true;
  item.status='starting';item.message='正在请求打开此平台的登录窗口…';
  renderLoginQueue(queue);
  try{
    const res=await api('/api/login/start',{method:'POST',body:{...queue.options,provider:item.provider,...(queue.batchId?{batch_id:queue.batchId}:{})}});
    if(!res.id)throw new Error('服务未返回授权会话编号，结果尚无法确认');
    queue.session=res.id;
    if(!queueActive(queue)){await cancelLoginSession(queue,res.id);return;}
    state.loginSession=res.id;
    item.status='waiting';item.message=res.message||(queue.batchId&&queue.index>0?'正在复用已登录的 LinuxDO 会话继续授权…':'请在浏览器中完成当前平台授权。');
    renderLoginQueue(queue);
    void pollLogin(queue);
  }catch(error){
    if(!queueActive(queue)){toast('授权请求结果尚未确认，请检查登录窗口与账号列表；队列已停止。');return;}
    item.status=error.definitive?'error':'unknown';
    item.message=error.definitive?error.message:`网络或响应异常：${error.message}。请求可能已到达服务，请先核对账号列表和登录窗口。`;
    renderLoginQueue(queue);
  }finally{queue.starting=false;}
}
async function pollLogin(queue){
  if(!queueActive(queue)||queue.polling||!queue.session)return;
  queue.polling=true;
  const id=queue.session,item=queue.items[queue.index];
  try{
    const result=await api(`/api/login/${encodeURIComponent(id)}`);
    if(!queueActive(queue)||queue.session!==id)return;
    item.message=result.message||'等待当前平台完成授权…';
    if(result.status==='success'){
      item.status='success';queue.session=null;state.loginSession=null;
      renderLoginQueue(queue);
      await refresh(true);
      if(queueActive(queue))advanceQueue(queue);
      return;
    }
    if(['error','cancelled','expired','unavailable','failed'].includes(result.status)){
      item.status='error';queue.session=null;state.loginSession=null;
      if(result.status==='unavailable')item.message=result.message||`平台不支持或未提供 ${methodName(queue.options.method)} 入口。`;
      renderLoginQueue(queue);return;
    }
    item.reused=!!result.batch_reused;item.canResume=!!result.verification_paused;item.canContinueOAuth=!!result.oauth_continue_available;
    item.status=result.stage==='linuxdo_home'?'oauth_home':result.stage==='resuming_oauth'?'oauth_returning':result.stage==='native_login'?'native':result.verification_auto?'detecting':result.verification_paused?'blocked':'waiting';renderLoginQueue(queue);
    loginPoll=setTimeout(()=>pollLogin(queue),1000);
  }catch(error){
    if(!queueActive(queue))return;
    item.status='network';item.message=`查询失败：${error.message}。可重试查询同一会话，不会再次创建授权。`;
    renderLoginQueue(queue);
  }finally{queue.polling=false;}
}
function advanceQueue(queue){
  if(!queueActive(queue))return;
  if(queue.index+1>=queue.items.length){queue.done=true;closeLoginBatch(queue);renderLoginQueue(queue);return;}
  queue.index++;
  // 等当前轮询退出后才发起下一平台，避免共享状态与轮询重叠。
  loginPoll=setTimeout(()=>startQueueItem(queue),0);
}
async function cancelLoginSession(queue,id){
  if(queue.cancelling)return;
  queue.cancelling=true;
  try{
    const result=await api(`/api/login/${encodeURIComponent(id)}/cancel`,{method:'POST',body:{}});
    if(result.status==='success')toast('队列已停止；当前平台在取消前已保存，账号会保留。');
    else toast('队列已停止，已完成的账号保留。');
    if(queue.session===id)queue.session=null;
    await refresh(true);
  }catch(error){toast(`队列已停止，但取消当前窗口未确认：${error.message}。请手动关闭登录窗口。`);}
  finally{queue.cancelling=false;}
}
async function toggleScheduler(){const s=state.data.settings;await api('/api/settings',{method:'PATCH',body:{scheduler_enabled:!s.scheduler_enabled,interval_hours:s.interval_hours}});await refresh(true);toast(!s.scheduler_enabled?'自动签到已启用':'自动签到已暂停');}
document.addEventListener('click',async e=>{const btn=e.target.closest('button');if(!btn)return;try{
 if(btn.dataset.view){state.view=btn.dataset.view;render();}
 else if(btn.dataset.filter){state.filter=btn.dataset.filter;render();}
 else if(btn.dataset.method){state.loginMethod=btn.dataset.method;state.reauth=isBrowser(btn.dataset.method);syncMethod();}
 else if(btn.dataset.action==='select-all-platforms'){state.selectedProviders=eligibleProviders().map(p=>p.id);platformPicker();}
 else if(btn.dataset.action==='cancel-login')closeModal();
 else if(btn.dataset.action==='assisted-checkin'){startAssistedQueue([Number(btn.dataset.id)]);}
 else if(btn.dataset.action==='assisted-queue'){startAssistedQueue(assistedPending().map(a=>a.id));}
 else if(btn.dataset.action==='assisted-skip'){const s=state.assisted;if(s&&!s.allDone&&s.id){const id=s.id,item=s.items[s.index];item.status='cancelled';item.message='已跳过，未记录签到结果。';stopLoginPoll();finishAssistedItem(s);void api(`/api/login/${encodeURIComponent(id)}/cancel`,{method:'POST',body:{}}).catch(()=>{});}}
 else if(btn.dataset.action==='assisted-cancel')closeModal();
 else if(btn.dataset.action==='assisted-resume'){const s=state.assisted;if(s&&!s.done&&s.canResume){s.canResume=false;s.message='正在核对本站身份与签到后余额…';renderAssisted();await api(`/api/login/${encodeURIComponent(s.id)}/resume`,{method:'POST',body:{}});}}
 else if(btn.dataset.action==='retry-login'){const q=state.loginQueue;if(queueActive(q)&&q.items[q.index].status==='error')void startQueueItem(q);}
 else if(btn.dataset.action==='skip-login'){const q=state.loginQueue;if(queueActive(q)&&q.items[q.index].status==='error'){q.items[q.index].status='skipped';advanceQueue(q);}}
 else if(btn.dataset.action==='resume-login'){const q=state.loginQueue;if(queueActive(q)&&q.session){await api(`/api/login/${encodeURIComponent(q.session)}/resume`,{method:'POST',body:{}});q.items[q.index].status='waiting';q.items[q.index].message='正在重新校验目标平台身份…';renderLoginQueue(q);}}
 else if(btn.dataset.action==='continue-oauth'){const q=state.loginQueue;if(queueActive(q)&&q.session&&q.items[q.index].canContinueOAuth){q.items[q.index].canContinueOAuth=false;q.items[q.index].status='oauth_returning';q.items[q.index].message='正在返回原站点继续授权…';renderLoginQueue(q);await api(`/api/login/${encodeURIComponent(q.session)}/continue-oauth`,{method:'POST',body:{}});}}
 else if(btn.dataset.action==='retry-poll'){const q=state.loginQueue;if(queueActive(q)&&q.items[q.index].status==='network')void pollLogin(q);}
 else if(btn.dataset.action==='connect-platform'){const a=state.data.accounts.find(x=>x.id===Number(btn.dataset.id));if(a&&isOAuth(a.login_via))accountModal(null,a);}
 else if(btn.dataset.action==='relogin'){const a=state.data.accounts.find(x=>x.id===Number(btn.dataset.id));if(!a)return;const method=a.provider==='anyrouter'?'manual':isBrowser(a.login_via)?a.login_via:'manual';launchLogin({provider:a.provider,method,interval_hours:a.interval_hours,name:a.name,account_id:a.id});}
 else if(btn.dataset.action==='dismiss-update'){state.updateDismissed=state.update?.latest;closeModal();}
 else if(btn.dataset.action==='start-update'){btn.disabled=true;await api('/api/update/install',{method:'POST',body:{}});state.updating=true;clearTimeout(updatePoll);renderUpdateProgress({phase:'downloading',percent:0,received:0,total:state.update?.asset?.size||0,version:state.update?.latest});void pollUpdate();}
 else if(btn.dataset.action==='add')accountModal();
 else if(btn.dataset.action==='close')closeModal();
 else if(btn.dataset.action==='settings')settingsModal();
 else if(btn.dataset.action==='edit')accountModal(state.data.accounts.find(a=>a.id===Number(btn.dataset.id)));
 else if(btn.dataset.action==='stop-run'){btn.disabled=true;const r=await api(`/api/accounts/${btn.dataset.id}/stop`,{method:'POST',body:{}});toast(r.message);await refresh(true);}
 else if(btn.dataset.action==='run'){btn.disabled=true;const r=await api(`/api/accounts/${btn.dataset.id}/run`,{method:'POST',body:{}});toast(r.queued?'已加入签到队列，正在连接站点':r.message||'该账号已在执行中');await refresh(true);}
 else if(btn.dataset.action==='run-all'){if(!state.data.accounts.some(a=>a.enabled))return toast('请先添加并启用一个账号');btn.disabled=true;const r=await api('/api/run-all',{method:'POST',body:{}});toast(r.queued?`已启动 ${r.queued} 个签到任务`:'任务已在执行中');await refresh(true);}
 else if(btn.dataset.action==='toggle-scheduler')await toggleScheduler();
 else if(btn.dataset.action==='modal-switch'){btn.classList.toggle('on');$('input[name="scheduler_enabled"]').value=btn.classList.contains('on');}
 else if(btn.dataset.action==='delete'){const a=state.data.accounts.find(x=>x.id===Number(btn.dataset.id));modal(`<div class="modal-head"><div><h2>删除账号？</h2><p>将从本机删除「${esc(a.name)}」的加密凭据与调度。</p></div></div><div class="notice">${icon('info')}已有运行日志会保留账号名称快照。此操作无法撤销，但不会影响站点上的账号。</div><div class="modal-actions"><button class="button secondary" data-action="close">取消</button><button class="button primary" style="background:#a4564e;border-color:#a4564e" data-action="confirm-delete" data-id="${a.id}">确认删除</button></div>`);}
 else if(btn.dataset.action==='confirm-delete'){await api(`/api/accounts/${btn.dataset.id}`,{method:'DELETE',body:{}});closeModal();toast('账号及其本机凭据已删除');await refresh(true);}
 else if(btn.dataset.action==='export'){const a=document.createElement('a');a.href='/api/logs/export';a.download='codefuel-logs.csv';a.click();toast('已导出当前日志');}
 else if(btn.dataset.action==='log'){const r=state.data.runs.find(x=>x.id===Number(btn.dataset.id));if(r)showRunDetail(r);}
 else if(btn.dataset.action==='account-log'){const a=state.data.accounts.find(x=>x.id===Number(btn.dataset.id));if(a)showAccountStatus(a);}
 }catch(err){toast(err.message||'操作未完成');await refresh(true);}finally{if(btn.isConnected)btn.disabled=false;}});
document.addEventListener('submit',async e=>{e.preventDefault();const submit=e.submitter;if(submit)submit.disabled=true;try{if(e.target.id==='account-form')await saveAccount(e.target);if(e.target.id==='provider-form')await saveProvider(e.target);if(e.target.id==='settings-form'){const body=Object.fromEntries(new FormData(e.target));body.scheduler_enabled=body.scheduler_enabled==='true';body.interval_hours=Number(body.interval_hours);await api('/api/settings',{method:'PATCH',body});closeModal();toast('定时设置已保存');await refresh(true);}}catch(err){toast(err.message);if(submit)submit.disabled=false;}});
document.addEventListener('input',e=>{if(e.target.id==='account-search'){state.query=e.target.value;const pos=e.target.selectionStart;render();const input=$('#account-search');input.focus();input.setSelectionRange(pos,pos);}});
document.addEventListener('change',e=>{
  if(e.target.id==='currency-picker'){state.currency=e.target.value;render();}
  if(['proxy_mode','proxy_auth','proxy_server'].includes(e.target.name))syncProxy();
  if(e.target.name==='providers'){state.selectedProviders=$$('input[name="providers"]:checked').map(input=>input.value);updateAccountSubmit();}
  if(e.target.name==='provider'&&!state.editing){state.selectedProviders=[e.target.value];updateAccountSubmit();}
});
document.addEventListener('input',e=>{if(e.target.name==='proxy_server')syncProxy();});
for(const event of ['input','change'])document.addEventListener(event,e=>{
  const form=e.target.closest('#account-form');
  if(form?.dataset.validationAttempted)validateAccountForm(form,false);
});
$('#modal').addEventListener('click',e=>{if(e.target===$('#modal'))closeModal();});
$('#modal').addEventListener('cancel',e=>{e.preventDefault();closeModal();});
window.__dqEnabledAccounts=()=>state.data?state.data.accounts.filter(a=>a.enabled).length:0;
$('#update-badge').addEventListener('click',()=>{if(state.updating)return;state.update?.has_update?showUpdateModal():checkUpdate(true);});
$('#app-version').addEventListener('click',()=>{if(!state.updating)checkUpdate(true);});
setInterval(()=>{if(!state.updating)checkUpdate();},24*3600*1000);
async function refreshLoop(silent=true){await refresh(silent);setTimeout(refreshLoop,5000);}
refreshLoop(false);
