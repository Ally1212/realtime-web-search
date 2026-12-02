"""Research workspace for the tenant-scoped Google domain API."""
from __future__ import annotations

from .ui_icons import icon


CSS = r'''
.gr-head{display:flex;justify-content:space-between;gap:18px;align-items:flex-start;flex-wrap:wrap}.gr-head h2{margin:0 0 6px}.gr-head p{margin:0;max-width:78ch}.gr-access{display:flex;align-items:center;gap:8px;flex-wrap:wrap;color:var(--muted);font-size:11px}.gr-state{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:20px;padding:5px 9px;background:white;color:#46566e;white-space:nowrap}.gr-state:before{content:"";width:7px;height:7px;border-radius:50%;background:#8a929c}.gr-state[data-state=ready]:before{background:var(--green)}.gr-state[data-state=blocked]:before{background:#b06000}.gr-tabs{display:flex;gap:3px;border-bottom:1px solid var(--line);margin:4px 0 22px;overflow-x:auto}.gr-tabs button{flex:none;border:0;border-bottom:2px solid transparent;border-radius:0;background:transparent!important;color:var(--muted);min-height:44px;padding:8px 14px;white-space:nowrap}.gr-tabs button[aria-selected=true]{border-bottom-color:var(--blue);color:#174ea6}.gr-panel[hidden],#grSessionPanel[hidden],#grExportScope[hidden]{display:none}.gr-extra{margin:12px 0}.gr-extra>summary{cursor:pointer;padding:10px 0;color:var(--muted)}#researchView:not([data-session="ready"])>:is(.gr-tabs,.gr-panel){display:none}#grSignIn[hidden]{display:none}.gr-grid{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(280px,.8fr);gap:20px}.gr-grid>*{min-width:0}.gr-source-list{display:flex;gap:7px;flex-wrap:wrap}.gr-chip{display:inline-flex;align-items:center;border:1px solid #dce3ed;border-radius:16px;padding:3px 9px;background:white;font-size:11px;color:#46566e}.gr-chip[data-state=covered]{border-color:#b9dfc6;background:#f1fbf4;color:#0d652d}.gr-chip[data-state=blocked]{border-color:#f0d1a9;background:#fff8ed;color:#8a4b00}.gr-form{display:grid;grid-template-columns:2fr 1.1fr .75fr .8fr .9fr .9fr;gap:12px;align-items:end}.gr-form label{margin:0;min-width:0}.gr-form input,.gr-form select{margin-top:5px}.gr-form .gr-wide{grid-column:span 2}.gr-form .gr-actions{grid-column:1/-1;display:flex;gap:9px;align-items:center;flex-wrap:wrap}.gr-meta{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:14px 0;color:var(--muted);font-size:11px}.gr-callout{border:1px solid #e2e8f1;background:#f8fafd;border-radius:9px;padding:12px 14px;font-size:12px;color:#42546c;line-height:1.75;margin:14px 0}.gr-error{border-color:#efc8c4;background:#fff7f6;color:#8c2d24}.gr-empty{border:1px dashed #d6dde7;border-radius:9px;background:#fcfdff;padding:24px 16px;text-align:center;color:var(--muted);font-size:12px}.gr-evidence{min-width:0;overflow-wrap:anywhere;margin-top:18px;border-top:1px solid var(--line);padding-top:18px}.gr-evidence pre{max-height:360px}.gr-link{appearance:none;border:0;background:transparent;color:#1558b0;padding:3px;min-height:28px;font:inherit;font-size:11px}.gr-link:hover{text-decoration:underline;background:transparent!important}.gr-artifact-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}.gr-artifact-grid>.panel{margin:0}.gr-artifact-grid h3{font-size:15px;margin:0 0 10px}.gr-code{max-height:360px}.gr-toolbar{display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}.gr-toolbar h3{margin:0}.gr-ops{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}.gr-ops>section{min-width:0}.gr-ops pre{max-height:420px}.gr-loading{display:inline-flex;align-items:center;gap:8px}.gr-loading:before{content:"";width:11px;height:11px;border:2px solid #d3e3fd;border-top-color:var(--blue);border-radius:50%;animation:spin .9s linear infinite}
.gr-history-controls{display:flex;gap:10px;align-items:end;flex-wrap:wrap}.gr-history-controls label{min-width:190px}.gr-history-controls select{margin-top:5px}.gr-history-list{display:grid;gap:12px}.gr-history-card{border:1px solid var(--line);border-radius:10px;background:#fff;padding:16px;min-width:0}.gr-history-card h3{font-size:14px;margin:0;overflow-wrap:anywhere}.gr-history-card .gr-meta{margin:8px 0}.gr-history-items{display:grid;gap:8px;margin-top:12px}.gr-history-item{border-top:1px solid #edf0f4;padding-top:8px;min-width:0}.gr-history-item a{color:var(--blue);font-weight:550;text-decoration:none;overflow-wrap:anywhere}.gr-history-item a:hover{text-decoration:underline}.gr-history-item p{margin:3px 0 0;color:var(--muted);font-size:11px;line-height:1.6;overflow-wrap:anywhere}.gr-history-more{font-size:11px;color:var(--muted);margin:10px 0 0}.gr-history-pager{display:flex;justify-content:flex-end;align-items:center;gap:10px;margin-top:12px}.gr-history-controls{padding:12px;background:#f8fafd;border-radius:9px}.gr-history-controls input{min-width:150px}.gr-history-card .gr-link{font-size:12px;max-width:100%;white-space:normal;overflow-wrap:anywhere;text-align:left}
@media(max-width:1150px){.gr-form{grid-template-columns:repeat(3,minmax(0,1fr))}.gr-form .gr-wide{grid-column:span 2}.gr-grid,.gr-artifact-grid,.gr-ops{grid-template-columns:1fr}}
@media(max-width:760px){.gr-head{gap:12px}.gr-form{grid-template-columns:1fr 1fr}.gr-form label:nth-of-type(1),.gr-form label:nth-of-type(2),.gr-form .gr-wide{grid-column:1/-1}.gr-actions button{flex:1}.gr-tabs button{padding:8px 10px;font-size:11px}.gr-meta{font-size:10px}.gr-artifact-grid{gap:12px}}
'''


SECTION = r'''
<section id="researchView" data-auth="account" data-session="loading" hidden>
<div id="grSessionPanel" class="panel" hidden>
  <div class="gr-head">
    <div class="gr-access"><span id="grAccessState" class="gr-state" role="status">正在确认登录</span><a id="grSignIn" href="/api/account/google/start?return=research" hidden>使用 Google 登录</a><button id="grRefreshAll" type="button" class="mini secondary">__REFRESH__刷新</button></div>
  </div>
</div>
<div class="gr-tabs" role="tablist" aria-label="搜索研究">
  <button id="grTabHistory" type="button" role="tab" aria-controls="grPanelHistory" aria-selected="true">历史记录</button>
  <button id="grTabCompare" type="button" role="tab" aria-controls="grPanelCompare" aria-selected="false" tabindex="-1">排名对比</button>
  <button id="grTabArtifacts" type="button" role="tab" aria-controls="grPanelArtifacts" aria-selected="false" tabindex="-1">证据与报告</button>
  <button id="grTabStatus" type="button" role="tab" aria-controls="grPanelStatus" aria-selected="false" tabindex="-1">数据说明</button>
</div>

<div id="grPanelStatus" class="gr-panel" hidden role="tabpanel" aria-labelledby="grTabStatus">
  <div class="panel">
    <div class="gr-toolbar"><h3>来源与权限</h3><button id="grRefreshStatus" type="button" class="mini secondary">刷新边界</button></div>
    <div id="grStatusSummary" aria-live="polite"><div class="gr-empty">正在读取已登记来源与域状态。</div></div>
    <div class="gr-grid" style="margin-top:20px">
      <section><h3>已授权来源</h3><div id="grSources"><div class="gr-empty">尚无来源信息。</div></div></section>
      <section><h3>Google 域状态</h3><div id="grDomains" class="gr-source-list"></div><p class="help">“未接入”表示没有通过该域的来源、资产、用途和读回门禁，不代表数据为空。</p></section>
    </div>
  </div>
<details id="grPanelOps" class="gr-extra"><summary>质量与用量</summary>
  <div class="panel">
    <div class="gr-toolbar"><h2 style="margin:0">质量与本地用量</h2><button id="grRefreshOps" type="button" class="mini secondary">刷新状态</button></div>
    <p class="help">这里只显示已接入的本地控制面操作。供应商费用、预算余额和计费单位没有账本时必须显示未覆盖。</p>
    <section><h3>旧库历史数据质量</h3><div id="grLegacyQuality" aria-live="polite"><div class="gr-empty">连接后读取已保存历史的覆盖与字段质量。</div></div></section><div class="gr-ops">
      <section><h3>正式观测质量</h3><div id="grQuality" aria-live="polite"><div class="gr-empty">尚无质量账。</div></div></section>
      <section><h3>本地用量</h3><div id="grUsage" aria-live="polite"><div class="gr-empty">读取用量需要管理角色。</div></div></section>
    </div>
  </div>
</details>
</div>

<div id="grPanelHistory" class="gr-panel" role="tabpanel" aria-labelledby="grTabHistory">
  <div class="panel">
    <div class="gr-toolbar"><div><h2 style="margin:0">已保存的搜索记录</h2><p class="help" style="margin:4px 0 0">读取现有公开搜索记录，不发起新采集。</p></div><span class="gr-chip">旧库数据 · Whale 未读回</span></div>
    <div class="gr-callout">按来源、关键词和采集时间筛选。缺失字段显示为未知。</div>
    <form id="grHistoryFilters" class="gr-history-controls"><label>数据来源<select id="grHistorySource"><option value="google_web">Google Web</option><option value="google_news">Google News</option><option value="google_trends">Google Trends</option></select></label><label>查询词<input id="grHistoryQuery" maxlength="300" placeholder="包含匹配"></label><label>域名<input id="grHistoryDomain" maxlength="253" placeholder="example.com"></label><label>开始 UTC<input id="grHistoryFrom" type="datetime-local"></label><label>结束 UTC<input id="grHistoryTo" type="datetime-local"></label><label>状态<select id="grHistoryStatus"><option value="">全部状态</option><option value="results">成功</option><option value="empty">空结果</option><option value="error">失败</option><option value="timeout">超时</option></select></label><button id="grRefreshHistory" type="submit" class="secondary">应用筛选</button><button id="grHistoryExportJson" type="button" class="mini secondary" disabled>导出当前页 JSON</button><button id="grHistoryExportCsv" type="button" class="mini secondary" disabled>导出当前页 CSV</button></form>
    <div id="grHistoryMeta" class="gr-meta" aria-live="polite"></div>
    <div id="grHistoryRows" class="gr-history-list" aria-live="polite"><div class="gr-empty">切换到此页会读取已保存的真实数据。</div></div><div id="grHistoryPager" class="gr-history-pager"></div><div id="grHistoryDetail" aria-live="polite"></div>
  </div>
<details id="grPanelNews" class="gr-extra"><summary>News 分析</summary><div class="panel"><div class="gr-toolbar"><h2>News 分析</h2><button id="grRefreshNews" class="mini secondary" type="button">重新统计</button></div><div class="gr-callout">News 列表顺序不是 Google 自然排名；新闻结果不代表完整媒体报道数量。链接解析以已保存的实际网址为准，重复链接只是重复候选。</div><div id="grNewsReport" aria-live="polite"><div class="gr-empty">连接后读取已保存的 News 数据。</div></div></div></details>
<details id="grPanelTrends" class="gr-extra"><summary>Trends 分析</summary><div class="panel"><div class="gr-toolbar"><h2>Trends 分析</h2><button id="grRefreshTrends" class="mini secondary" type="button">重新统计</button></div><div class="gr-callout">当前 Trends 数据是 Trending Now RSS 热门话题观测，不是关键词历史热度曲线，也不是绝对搜索量。话题本身没有域名；域名只筛选相关报道。</div><div id="grTrendsReport" aria-live="polite"><div class="gr-empty">连接后读取已保存的 Trends 数据。</div></div></div></details>
</div>

<div id="grPanelCompare" class="gr-panel" hidden role="tabpanel" aria-labelledby="grTabCompare">
  <div class="panel">
    <div class="product-panel-head"><h2>固定窗口与目标域名</h2><p>选择一个明确的 UTC 窗口和已登记来源，比较相同 query-run 分母下的自然排名覆盖。排名不是流量。</p></div>
    <form id="grCompareForm" class="gr-form">
      <label class="gr-wide">目标域名（2–10 个，逗号分隔）<input id="grDomainsInput" required maxlength="1600" placeholder="example.com, competitor.com"></label>
      <label>来源<select id="grSource"><option value="">全部已授权来源</option></select></label>
      <label>国家<input id="grCountry" maxlength="2" pattern="[A-Z]{2}" placeholder="US"></label>
      <label>设备<select id="grDevice"><option value="">全部设备</option><option value="desktop">桌面</option><option value="mobile">移动</option><option value="tablet">平板</option></select></label>
      <label>Surface<input id="grSurface" maxlength="80" placeholder="web"></label>
      <label>指标<select id="grMetric"><option value="top10_share">Top 10 覆盖</option><option value="top3_share">Top 3 覆盖</option><option value="median_position">最佳位置中位数</option><option value="unique_urls">唯一 URL 数</option></select></label>
      <label>开始（本地时区）<input id="grObservedFrom" type="datetime-local" required></label>
      <label>结束（本地时区）<input id="grObservedTo" type="datetime-local" required></label>
      <div class="gr-actions"><button type="submit">比较固定观测集</button><button id="grExportScope" type="button" class="secondary" disabled>导出同一观测运行清单</button><span id="grCompareStatus" class="help" aria-live="polite"></span></div>
    </form>
    <div class="gr-callout">只有在同一来源、市场、设备、surface 与窗口内才比较。缓存运行从有效分母排除；未知自然位置不补成深度外。网页不启动采集。</div>
    <div id="grCompareResult" aria-live="polite"><div class="gr-empty">选择目标域名后比较已保存的观测。</div></div>
    <div id="grPagesResult"></div>
    <div id="grEvidenceResult"></div>
  </div>
</div>

<div id="grPanelArtifacts" class="gr-panel" hidden role="tabpanel" aria-labelledby="grTabArtifacts">
  <div class="panel">
    <div class="gr-toolbar"><div><h2 style="margin:0">冻结产出</h2><p class="help" style="margin:4px 0 0">导出、分析任务与报告只引用冻结 manifest；下载和查看时重新检查当前权限与期限。</p></div><button id="grRefreshArtifacts" type="button" class="mini secondary">刷新产出</button></div>
    <div id="grArtifactsStatus" class="gr-meta" aria-live="polite"></div>
    <div class="gr-artifact-grid">
      <section class="panel"><div class="gr-toolbar"><h3>导出</h3><a href="/v1/google/openapi.json" target="_blank" rel="noopener" class="help">OpenAPI</a></div><div id="grExports"><div class="gr-empty">尚无导出。</div></div></section>
      <section class="panel"><div class="gr-toolbar"><h3>确定性报告</h3><span class="help">不使用 LLM</span></div><div id="grReports"><div class="gr-empty">尚无报告。</div></div><div id="grReportDetail"></div></section>
      <section class="panel"><div class="gr-toolbar"><h3>分析任务</h3><span class="help">queued 不等于成功</span></div><div id="grJobs"><div class="gr-empty">尚无任务。</div></div></section>
      <section class="panel"><div class="gr-toolbar"><h3>监测与收藏</h3><span class="help">只配置，不启动调度</span></div><div id="grConfigs"><div class="gr-empty">尚无配置。</div></div></section>
    </div>
  </div>
</div>

</section>
'''


JS = r'''
const grSiteSession=$('researchView').dataset.auth==='site';
const grTabNames=['History','Compare','Artifacts','Status'];
const grState={loaded:false,status:null,connections:null,compare:null,selection:null};
function grIcon(name){return uiIcons[name]?`<svg class="mi" viewBox="0 0 24 24" aria-hidden="true">${uiIcons[name]}</svg>`:'';}
function grErrorText(error){return error?.message||'请求失败';}
function grEnvelopeError(payload,status){const item=payload?.errors?.[0];return Error((typeof googleResearchError==='function'&&googleResearchError(payload,status))||(item?`${item.code}：${item.message}`:payload?.error||`请求失败 ${status}`));}
async function grFetch(path,options={}){
  const prefix=grSiteSession?'/api/site/research/':'/api/account/research/';
  const url=path.replace(/^\/v1\/google\//,prefix);
  const headers={...(options.body?{'Content-Type':'application/json'}:{}),...(options.headers||{})};
  const request={...options,headers,credentials:'same-origin',
    ...(options.body?{body:JSON.stringify(options.body)}:{})};
  const sharedRead=typeof googleResearchRead==='function';
  const read=sharedRead?googleResearchRead:fetch;
  let response=await read(url,request);
  if(!sharedRead&&response.status===429&&(!options.method||options.method==='GET')&&response.headers.get('Retry-After')==='1'){
    await new Promise(resolve=>setTimeout(resolve,1000));
    response=await fetch(url,request);
  }
  if(response.status===401){grState.loaded=false;grSetAccess('请先登录','signed-out');}
  return response;
}
async function grApi(path,options={}){
  const response=await grFetch(path,options);
  let payload;try{payload=await response.json();}catch{throw Error(`读取失败 ${response.status}`);}
  if(!response.ok)throw grEnvelopeError(payload,response.status);
  return payload;
}
function grSetAccess(text,state){
  const el=$('grAccessState');
  el.textContent=text;el.dataset.state=state;
  $('researchView').dataset.session=state;
  $('grSessionPanel').hidden=state!=='signed-out'&&state!=='blocked';
  $('grSignIn').hidden=state!=='signed-out';
  $('grRefreshAll').hidden=state==='signed-out';
}
function grMeta(meta){if(!meta)return '';const coverage=meta.coverage||{};return `<div class="gr-meta"><span class="gr-state">${esc(meta.quality||'unknown')}</span>${coverage.status?`<span class="gr-chip">${esc(coverage.status)}</span>`:''}${meta.data_as_of?`<span>数据时点 ${esc(time(meta.data_as_of))}</span>`:''}${meta.rights_expiry?`<span>权限期限 ${esc(time(meta.rights_expiry))}</span>`:''}${meta.input_manifest_id?`<span>manifest ${esc(meta.input_manifest_id)}</span>`:''}</div>`;}
function grValue(value,metric){if(value==null)return '未观测';if(metric==='median_position')return `第 ${esc(value)} 名`;if(metric==='unique_urls')return fmt(value);return `${Math.round(value*10000)/100}%`;}
function grSourceKey(source){return `${source.source_adapter}\u0000${source.source_version}`;}
function grPopulateSources(connections){const select=$('grSource'),old=select.value,seen=new Map();for(const item of connections||[]){const source={source_adapter:item.source_adapter,source_version:item.source_version};const key=grSourceKey(source);if(source.source_adapter&&source.source_version&&!seen.has(key))seen.set(key,source);}select.innerHTML='<option value="">全部已授权来源</option>'+[...seen.values()].map(x=>`<option value="${esc(grSourceKey(x))}">${esc(x.source_adapter)} · ${esc(x.source_version)}</option>`).join('');if([...select.options].some(x=>x.value===old))select.value=old;}
function grRenderStatus(capabilities,connections){const sources=capabilities.sources||[],domains=capabilities.domains||[];grSetAccess('','ready');$('grStatusSummary').innerHTML=`<div class="gr-meta"><span class="gr-state" data-state="${sources.length?'ready':'blocked'}">${sources.length?sources.length+' 个已登记来源':'没有已登记来源'}</span><span class="gr-chip">接口状态 ${esc(capabilities.contract_status||'unknown')}</span><span class="gr-chip">实时查询 ${capabilities.live_enabled?'已启用':'关闭'}</span></div><div class="gr-callout">${sources.length?'只有下列来源同时满足资产、字段、用途、期限与读回门禁时才返回数字；其余操作会明确拒绝。':'当前租户没有满足门禁的来源。页面不会用旧采集入口、空数组或本地缓存替代正式读回。'}</div>`;const fields=['source_adapter','source_version','source_api_version','approved','production_approved','fields'];const rows=sources.map(x=>`<tr><td>${esc(x.source_adapter)}<div class="help">${esc(x.source_version)}</div></td><td>${esc(x.source_api_version||'未知')}</td><td>${x.production_approved?'生产读回获批':'未获批'}</td><td>${(x.fields||[]).length} 个字段<div class="help">${esc((x.fields||[]).map(f=>f.field||f.name).slice(0,8).join('、')||'无')}</div></td></tr>`);$('grSources').innerHTML=rows.length?productTable(['来源 / 版本','API 版本','准入','字段'],rows):'<div class="gr-empty">没有可用来源。</div>';$('grDomains').innerHTML=domains.map(x=>`<span class="gr-chip" data-state="${x.status==='not_covered'?'blocked':'covered'}">${esc(x.id)} · ${esc(x.status)}</span>`).join('');grPopulateSources(connections);}
async function grLoadStatus(){const caps=await grApi('/v1/google/capabilities');const connections=await grApi('/v1/google/connections?limit=100');grState.status=caps;grState.connections=connections.data.connections||[];grRenderStatus(caps.data,grState.connections);}
function grDefaultWindow(){const end=new Date(),start=new Date(end.getTime()-7*86400000);const local=x=>{const d=new Date(x.getTime()-x.getTimezoneOffset()*60000);return d.toISOString().slice(0,16);};$('grObservedTo').value=local(end);$('grObservedFrom').value=local(start);}
function grUtc(value){return new Date(value).toISOString();}
function grSelection(){const raw=$('grSource').value,source=raw?raw.split('\u0000'):[];const p={observed_from:grUtc($('grObservedFrom').value),observed_to:grUtc($('grObservedTo').value),domains:$('grDomainsInput').value.trim(),metric:$('grMetric').value};if(source[0]){p.source=source[0];p.source_version=source[1];}if($('grCountry').value.trim())p.country=$('grCountry').value.trim().toUpperCase();if($('grDevice').value)p.device=$('grDevice').value;if($('grSurface').value.trim())p.surface=$('grSurface').value.trim();return p;}
function grFilters(selection){const out={...selection};for(const key of ['domains','metric'])delete out[key];return out;}
function grEvidenceButtons(items){if(!items?.length)return '<span class="help">无可见证据</span>';return items.slice(0,3).map(x=>`<button type="button" class="gr-link" data-gr-evidence="${esc(x.evidence_id)}">查看证据</button>`).join('');}
function grRenderCompare(payload){grState.compare=payload;const d=payload.data,meta=payload.meta||{},coverage=d.coverage||{};const rows=d.domains.map(x=>`<tr><td>${esc(x.domain)}<div class="help">${esc(x.domain_id)}</div></td><td><strong>${grValue(x.value,d.metric)}</strong>${x.denominator!=null?`<div class="help">${fmt(x.numerator)} / ${fmt(x.denominator)}</div>`:''}</td><td>${x.interval==null?'<span class="help">未校准区间</span>':esc(x.interval)}</td><td>${grEvidenceButtons(x.recent_evidence)}<div class="help">${x.recent_evidence_total||0} 条可下钻观测${x.recent_evidence_truncated?'，显示最近 3 条':''}</div></td><td><button type="button" class="mini secondary" data-gr-pages="${esc(x.domain_id)}">页面下钻</button></td></tr>`);const pairs=d.pairwise_differences.map(x=>`<tr><td>${esc(x.left_domain_id)} − ${esc(x.right_domain_id)}</td><td>${grValue(x.left_minus_right,d.metric)}</td><td>${x.compatible_denominator?'同分母':'分母不同'}</td></tr>`);$('grCompareResult').innerHTML=grMeta(meta)+`<div class="product-statline"><div><strong>${fmt(coverage.runs_total||0)}</strong><small>计划运行</small></div><div><strong>${fmt(coverage.succeeded_runs||0)}</strong><small>成功运行</small></div><div><strong>${fmt(coverage.cached_runs_excluded||0)}</strong><small>缓存排除</small></div><div><strong>${fmt(coverage.incomplete_runs||0)}</strong><small>不完整运行</small></div></div><p class="analysis-source-caption">${esc(d.method)}；固定 universe ${esc(d.universe?.universe_id||'未提供')}。${d.causal_claim?'不得宣称因果。':'只作描述性比较，不归因算法或业务结果。'}</p>`+productTable(['目标域名','指标与分母','区间','证据','下钻'],rows)+(pairs.length?'<div class="analysis-report-section"><h3>成对差异</h3>'+productTable(['比较','差值','分母'],pairs)+'</div>':'')+`<p class="help">${esc(d.not_user_traffic?'排名覆盖不是真实用户流量或曝光份额。':'范围限制未声明。')}</p>`;$('grExportScope').disabled=false;}
async function grRunCompare(event){if(event)event.preventDefault();$('grCompareStatus').innerHTML='<span class="gr-loading">读取并复核固定版本…</span>';$('grCompareResult').innerHTML='<div class="gr-empty">正在读取观测。</div>';try{const selection=grSelection();const query=new URLSearchParams(selection);const payload=await grApi('/v1/google/comparisons?'+query);grState.selection=selection;grRenderCompare(payload);$('grCompareStatus').textContent='已应用当前固定窗口';}catch(error){$('grCompareStatus').textContent='';$('grCompareResult').innerHTML=`<div class="gr-callout gr-error">${esc(grErrorText(error))}</div>`;throw error;}}
async function grLoadPages(domainId){if(!grState.selection)return;$('grPagesResult').innerHTML='<div class="gr-empty">正在读取页面证据。</div>';try{const p=new URLSearchParams(grFilters(grState.selection));p.set('limit','20');const payload=await grApi('/v1/google/domains/'+encodeURIComponent(domainId)+'/pages?'+p),rows=payload.data.pages.map(x=>`<tr><td><a href="${safeLink(x.target_url)}" target="_blank" rel="noopener noreferrer">${esc(x.target_url)}</a><div class="help">${esc(x.page_id)}</div></td><td>${x.median_best_position==null?'未观测':x.median_best_position}</td><td>${grValue(x.top10_share?.value,'top10_share')}<div class="help">${fmt(x.top10_share?.numerator)} / ${fmt(x.top10_share?.denominator)}</div></td><td>${grEvidenceButtons(x.recent_evidence)}</td></tr>`);$('grPagesResult').innerHTML='<div class="analysis-report-section"><h3>'+esc(domainId)+' 的页面</h3>'+grMeta(payload.meta)+productTable(['页面','最佳位置中位数','Top 10','证据'],rows)+'</div>';}catch(error){$('grPagesResult').innerHTML=`<div class="gr-callout gr-error">${esc(grErrorText(error))}</div>`;}}
async function grLoadEvidence(evidenceId){$('grEvidenceResult').innerHTML='<div class="gr-empty">正在复核固定文档版本。</div>';try{const payload=await grApi('/v1/google/evidence/'+encodeURIComponent(evidenceId)),d=payload.data,obs=d.evidence||{},items=obs.items||[],features=obs.features||[];const itemRows=items.slice(0,25).map(x=>`<tr><td>${esc(x.result_type)}</td><td>${x.organic_position==null?'未知':x.organic_position}</td><td>${x.target_url?`<a href="${safeLink(x.target_url)}" target="_blank" rel="noopener noreferrer">${esc(x.title||x.target_url)}</a>`:'链接未提供'}</td><td>${esc(x.publication_source||'未知')}</td></tr>`);$('grEvidenceResult').innerHTML=`<div class="gr-evidence"><div class="gr-toolbar"><h3>许可内证据</h3><button type="button" class="gr-link" data-gr-close-evidence>收起</button></div>${grMeta(payload.meta)}<div class="gr-meta"><span class="gr-chip">${esc(d.versions.source_adapter)} · ${esc(d.versions.source_api_version)}</span><span class="gr-chip">parser ${esc(d.versions.parser_version)}</span><span class="gr-chip">${esc(d.scope)}</span></div><p class="analysis-source-caption">source ${esc(d.versions.license_id)} / ${esc(d.versions.license_version)}；${esc(d.additivity[d.metric_definitions?.[0]?.id]||'各指标分别定义可加性')}。${esc(items.length>25?'仅显示前 25 条；完整许可内事实由冻结导出承担。':'')}</p>${productTable(['类型','自然位置','页面','发布来源'],itemRows)}${features.length?'<h3>Feature</h3><pre class="product-code gr-code">'+esc(JSON.stringify(features,null,2))+'</pre>':''}</div>`;$('grEvidenceResult').scrollIntoView({behavior:matchMedia('(prefers-reduced-motion:reduce)').matches?'instant':'smooth',block:'start'});}catch(error){$('grEvidenceResult').innerHTML=`<div class="gr-callout gr-error">${esc(grErrorText(error))}</div>`;}}
async function grExportScope(){if(!grState.selection)return;const fields=['query_id','variant_id','run_id','status','requested_depth','returned_depth','complete','cache_hit','observed_at','evidence','evidence_id','grant_version','projection_hash'];try{$('grCompareStatus').innerHTML='<span class="gr-loading">创建冻结导出…</span>';const payload=await grApi('/v1/google/exports',{method:'POST',headers:{'Idempotency-Key':'ui-research-'+crypto.randomUUID()},body:{source_path:'/observations',filters:grFilters(grState.selection),fields,format:'jsonl'}});$('grCompareStatus').textContent=payload.data.status==='succeeded'?'已创建冻结导出':'导出已排队';notice('已创建与当前窗口绑定的观测运行导出');await grLoadArtifacts();}catch(error){$('grCompareStatus').textContent='';notice(grErrorText(error),true);}}
function grArtifactEmpty(text){return `<div class="gr-empty">${esc(text)}</div>`;}
function grRenderExports(data){if(data.__error){$('grExports').innerHTML=`<div class="gr-callout gr-error">${esc(data.__error)}</div>`;return;}const rows=(data.exports||[]).map(x=>`<tr><td>${esc(x.filename)}<div class="help">${esc(x.export_id)}</div></td><td>${esc(x.status)}<div class="help">${fmt(x.row_count)} 行</div></td><td>${x.expires_at?esc(time(x.expires_at)):'—'}</td><td><div class="row-actions">${x.download_path?`<button type="button" class="mini secondary" data-gr-download="${esc(x.export_id)}">${grIcon('download')}下载</button>`:''}${!grSiteSession&&x.manifest_id?`<button type="button" class="mini secondary" data-gr-report="${esc(x.manifest_id)}">生成报告</button>`:''}</div></td></tr>`);$('grExports').innerHTML=rows.length?productTable(['文件 / 编号','状态','到期','操作'],rows):grArtifactEmpty('当前研究空间暂无导出。');}
function grRenderJobs(data){if(data.__error){$('grJobs').innerHTML=`<div class="gr-callout gr-error">${esc(data.__error)}</div>`;return;}const rows=(data.jobs||[]).map(x=>`<tr><td>${esc(x.analysis_type||x.job_id)}<div class="help">${esc(x.job_id)}</div></td><td>${esc(x.status)}<div class="help">${x.progress?`${fmt(x.progress.done)} / ${fmt(x.progress.total)}`:''}</div></td><td>${x.expires_at?esc(time(x.expires_at)):'—'}</td></tr>`);$('grJobs').innerHTML=rows.length?productTable(['任务','状态','到期'],rows):grArtifactEmpty('尚无分析任务；queued 不冒充成功。');}
function grRenderReports(data){if(data.__error){$('grReports').innerHTML=`<div class="gr-callout gr-error">${esc(data.__error)}</div>`;return;}const rows=(data.reports||[]).map(x=>`<tr><td>${esc(x.research_question||x.report_id)}<div class="help">${esc(x.report_id)}</div></td><td>${esc(time(x.generated_at))}<div class="help">到期 ${esc(time(x.expires_at))}</div></td><td><button type="button" class="gr-link" data-gr-open-report="${esc(x.report_id)}">查看</button></td></tr>`);$('grReports').innerHTML=rows.length?productTable(['研究问题 / 编号','生成','操作'],rows):grArtifactEmpty('尚无确定性报告。可从导出 manifest 生成。');}
function grRenderConfigs(monitors,watchlists,errors){const rows=[];for(const x of monitors?.monitors||[])rows.push(`<tr><td>监测<div class="help">${esc(x.name||x.monitor_id)}</div></td><td>${esc(x.scheduler_state||'not_connected_no_scheduler')}</td></tr>`);for(const x of watchlists?.watchlists||[])rows.push(`<tr><td>收藏清单<div class="help">${esc(x.name||x.watchlist_id)}</div></td><td>${fmt((x.items||[]).length)} 项</td></tr>`);$('grConfigs').innerHTML=rows.length?productTable(['配置','状态'],rows):grArtifactEmpty(errors.length?errors.map(grErrorText).join('；'):'尚无监测或收藏配置。');}
async function grTry(path){try{return await grApi(path);}catch(error){return {__error:grErrorText(error)};}}
async function grReadParts(paths){const values=[];for(const path of paths)values.push(await grTry(path));return values;}
async function grLoadArtifacts(){$('grArtifactsStatus').innerHTML='<span class="gr-loading">读取冻结产出…</span>';const [exports,jobs,reports,monitors,watchlists]=await grReadParts(['/v1/google/exports?limit=20','/v1/google/analysis-jobs?limit=20','/v1/google/reports?limit=20','/v1/google/monitors?limit=20','/v1/google/watchlists?limit=20']);grRenderExports(exports.data||exports);grRenderJobs(jobs.data||jobs);grRenderReports(reports.data||reports);grRenderConfigs(monitors.data,watchlists.data,[exports,jobs,reports,monitors,watchlists].filter(x=>x.__error));const failures=[exports,jobs,reports,monitors,watchlists].filter(x=>x.__error);$('grArtifactsStatus').textContent=failures.length?'部分产出读取失败；各区块保留明确错误，不显示为空。':'已读取 '+time(new Date().toISOString());}
async function grDownloadExport(exportId){try{const response=await grFetch('/v1/google/exports/'+encodeURIComponent(exportId)+'/content');if(!response.ok){let payload={};try{payload=await response.json();}catch{}throw grEnvelopeError(payload,response.status);}saveBlob(await response.blob(),'google-domain-'+exportId.replace(/[^a-zA-Z0-9_-]/g,'-')+'.jsonl');}catch(error){notice(grErrorText(error),true);}}
async function grCreateReport(manifestId){try{const payload=await grApi('/v1/google/reports',{method:'POST',headers:{'Idempotency-Key':'ui-report-'+crypto.randomUUID()},body:{manifest_id:manifestId,report_type:'deterministic',research_question:'这份冻结观测范围内哪些结论可复核？'}});grRenderReportDetail(payload);await grLoadArtifacts();}catch(error){notice(grErrorText(error),true);}}
function grRenderReportDetail(payload){const d=payload.data||payload;const conclusions=(d.conclusions||[]).map(x=>`<li><strong>${esc(x.value==null?'未计算':x.value)} ${esc(x.unit||'')}</strong>：${esc(x.statement)}${x.denominator!=null?`<span class="help">分母 ${fmt(x.denominator)}</span>`:''}</li>`).join('');const limits=(d.limitations||[]).map(x=>`<li>${esc(x)}</li>`).join('');const actions=(d.pending_verification_actions||[]).map(x=>`<li>${esc(x.description)}</li>`).join('');$('grReportDetail').innerHTML=`<div class="gr-evidence"><div class="gr-toolbar"><h3>报告 ${esc(d.report_id)}</h3><button type="button" class="gr-link" data-gr-close-report>收起</button></div>${grMeta(payload.meta)}<p class="analysis-source-caption">manifest ${esc(d.manifest_id)} · 输入 ${esc(d.input_manifest_sha256)} · 报告 ${esc(d.report_sha256)}</p><h3>结论</h3><ul>${conclusions}</ul><h3>反例</h3><pre class="product-code gr-code">${esc(JSON.stringify(d.counterexamples||[],null,2))}</pre><h3>限制</h3><ul>${limits}</ul><h3>待验证行动</h3><ul>${actions}</ul></div>`;$('grReportDetail').scrollIntoView({block:'start'});}
async function grOpenReport(reportId){try{grRenderReportDetail(await grApi('/v1/google/reports/'+encodeURIComponent(reportId)));}catch(error){notice(grErrorText(error),true);}}
function grRenderLegacyQuality(payload){const d=payload.data||{},rows=d.sources||[];if(payload.__error){$('grLegacyQuality').innerHTML=`<div class="gr-callout gr-error">${esc(payload.__error)}</div>`;return;}$('grLegacyQuality').innerHTML=`<div class="gr-meta"><span class="gr-chip">真实历史请求 · 数据库投影</span><span>生成 ${esc(time(d.generated_at))}</span><span>最早 ${grHistoryValue(d.observed_from)}</span><span>最新 ${grHistoryValue(d.observed_to)}</span><span>新增采集：否</span></div>${productTable(['来源','请求 / 成功 / 空 / 失败','查询词','结果记录','自然排名','标题','摘要','发布者','流量标记','投影'],rows.map(x=>`<tr><td>${esc(({google_web:'Web · OpenSERP',google_news:'News · RSS',google_trends:'Trends · Trending Now RSS'})[x.source]||x.source)}<div class="help">最近读取 ${grHistoryValue(x.last_read)}</div></td><td>${fmt(x.requests)} / ${fmt(x.successful)} / ${fmt(x.empty)} / ${fmt(x.failed)}</td><td>${fmt(x.queries)}</td><td>${fmt(x.records)}</td><td>${x.source==='google_web'?`${fmt(x.rank_provided)} / ${fmt(x.records)}`:'不适用'}</td><td>${fmt(x.title_provided)} / ${fmt(x.records)}</td><td>${x.source==='google_web'?`${fmt(x.snippet_provided)} / ${fmt(x.records)}`:'不适用'}</td><td>${x.source==='google_news'?`${fmt(x.publisher_provided)} / ${fmt(x.records)}`:'不适用'}</td><td>${x.source==='google_trends'?`${fmt(x.traffic_label_provided)} / ${fmt(x.records)}`:'不适用'}</td><td>${fmt(x.requests)} / ${fmt(x.raw_requests)}${x.projection_pending?' · 待投影 '+fmt(x.projection_pending):''}</td></tr>`))}<p class="help">News 未解析链接 ${fmt(rows.find(x=>x.source==='google_news')?.unresolved_news_links||0)}；Trends 相关报道 ${fmt(rows.find(x=>x.source==='google_trends')?.child_articles||0)}；Trends 数值历史曲线：未覆盖。字段比例只相对于对应来源已保存结果。</p><div class="gr-callout">${esc((d.limitations||[]).join(' '))}</div>`;}
function grRenderQuality(payload){const d=payload.data||{},sources=d.sources||[];if(d.__error){$('grQuality').innerHTML=`<div class="gr-callout gr-error">${esc(d.__error)}</div>`;return;}$('grQuality').innerHTML=`<div class="gr-meta"><span class="gr-chip">${fmt(d.registry_entries||sources.length)} 个登记来源</span><span class="gr-chip">${esc(d.observation_quality?.availability||d.observation_quality?.status||'not_covered')}</span></div><pre class="product-code gr-code">${esc(JSON.stringify(d,null,2))}</pre>`;}
function grRenderUsage(payload){const d=payload.data||{};if(d.__error){$('grUsage').innerHTML=`<div class="gr-callout gr-error">${esc(d.__error)}</div>`;return;}const local=d.local||{};$('grUsage').innerHTML=`<div class="gr-meta">${Object.entries(local).map(([key,value])=>`<span class="gr-chip">${esc(key)} · ${esc(value.count==null?value.state||'未初始化':fmt(value.count))}</span>`).join('')}</div><div class="gr-callout">${esc(d.not_claimed?.join('、')||'未声明供应商费用与额度')}</div><pre class="product-code gr-code">${esc(JSON.stringify({provider_usage:d.provider_usage,fees:d.fees,source_quota:d.source_quota},null,2))}</pre>`;}
async function grLoadOps(){$('grLegacyQuality').innerHTML='<div class="gr-empty">统计旧库历史数据…</div>';$('grQuality').innerHTML='<div class="gr-empty">读取质量账…</div>';$('grUsage').innerHTML='<div class="gr-empty">读取本地用量…</div>';const [legacy,quality,usage]=await grReadParts(['/v1/google/legacy-analysis/quality','/v1/google/quality','/v1/google/usage']);grRenderLegacyQuality(legacy);grRenderQuality(quality);grRenderUsage(usage);}
function grHistoryValue(value){return value==null||value===''||value==='unknown'?'未知':esc(String(value));}
function grHistoryStatus(value){return ({results:'有结果',empty:'空结果',error:'失败',timeout:'超时'})[value]||value||'未知';}
function grHistoryItem(item){if(item.kind==='keyword_interest_over_time'){const series=item.numeric_trend_series;return `<div class="gr-history-item"><strong>${esc(item.topic||'关键词未知')}</strong><p>相对热度 · ${fmt(series?.points?.length||0)} 个时间点</p></div>`;}const headline=item.title||item.topic||item.url||'标题未知';const target=item.publisher_url||item.url;const link=target?`<a href="${safeLink(target)}" target="_blank" rel="noopener noreferrer">${esc(headline)}</a>`:`<strong>${esc(headline)}</strong>`;const parts=item.kind==='organic'?[`自然位置 ${grHistoryValue(item.organic_position)}`,`源绝对排名 ${grHistoryValue(item.source_absolute_rank)}`]:item.kind==='news_index'?[`新闻列表顺序 ${grHistoryValue(item.feed_position)}`,`媒体 ${grHistoryValue(item.publisher)}`,`出版者网址 ${item.publisher_url?'已解析':'未知'}`,`发布时间 ${grHistoryValue(item.published_at)}`,`链接状态 ${grHistoryValue(item.link_status)}`]:[`热门话题顺序 ${grHistoryValue(item.feed_position)}`,`搜索量原始标记 ${grHistoryValue(item.approx_traffic_label)}`,`相关报道 ${fmt(item.articles?.length||0)} 条`];return `<div class="gr-history-item">${link}<p>${parts.join(' · ')}</p>${item.snippet?`<p>${esc(item.snippet)}</p>`:''}${item.kind==='trending_now_topic'?(item.articles||[]).map(a=>`<p>相关报道 · ${esc(a.publisher||'来源未知')} · ${a.url?`<a href="${safeLink(a.url)}" target="_blank" rel="noopener noreferrer">${esc(a.title||a.url)}</a>`:esc(a.title||'链接未知')}</p>`).join(''):''}</div>`;}
function grHistoryCard(row){const source={google_web:'Google Web',google_news:'Google News',google_trends:'Google Trends'}[row.source]||row.source;const conditions=row.query_conditions||{};const items=row.items||[];return `<article class="gr-history-card"><h3>${esc(row.source==='google_trends'?'当前热门话题':row.query||'查询词未知')}</h3><div class="gr-meta"><span class="gr-chip">${esc(source)}</span><span>采集完成 ${esc(time(row.completed_at))}</span><span>请求状态 ${esc(grHistoryStatus(row.classification))}</span><span>${row.availability==='source_error'?'源请求失败 · 结果数未知':fmt(items.length)+' 项'}</span></div><div class="gr-meta"><span>地区 ${grHistoryValue(conditions.country_code)}</span><span>语言 ${grHistoryValue(conditions.language_code)}</span><span>设备 ${grHistoryValue(conditions.device)}</span><span>精确位置 ${esc(conditions.location_precision==='unknown'?'未知':'已记录')}</span><span>缓存 ${grHistoryValue(row.cache_status)}</span><span>源观测时间 ${grHistoryValue(row.source_observed_at)}</span></div><button type="button" class="gr-link" data-gr-request="${esc(row.request_id)}">查看请求 ${esc(row.request_id)}</button>${items.length?`<details><summary>查看本次保存的结果</summary><div class="gr-history-items">${items.slice(0,10).map(grHistoryItem).join('')}</div>${items.length>10?`<p class="gr-history-more">本次预览前 10 项，共 ${fmt(items.length)} 项；完整结果可在「数据集」查看。</p>`:''}</details>`:'<p class="help">本次没有可展示的结果；空结果与请求失败按实际状态区分。</p>'}</article>`;}
let grHistoryCursor='',grHistoryNext='',grHistoryPage=1,grHistoryFilters='',grHistoryRows=[];
function grHistoryParams(){const p=new URLSearchParams({source:$('grHistorySource').value,limit:'20'});for(const [id,key] of [['grHistoryQuery','query'],['grHistoryDomain','domain'],['grHistoryStatus','classification']]){const v=$(id).value.trim();if(v)p.set(key,v);}for(const [id,key] of [['grHistoryFrom','from'],['grHistoryTo','to']]){const v=$(id).value;if(v)p.set(key,new Date(v).toISOString());}return p;}
function grDeliveryLabel(d){const f=d?.full_run_sample;if(f?.integrity_verified)return `Whale 完整快照样本：${fmt(f.actual_occurrences)}/${fmt(f.expected_occurrences)} 条已读回${f.platform_quality==='low'?'（平台质量标记：low）':''}${f.stale?'（核查已超过一天）':''}${d.raw_hash_mismatches?'；旧样本 '+fmt(d.raw_hash_mismatches)+' 条待对账':''}`;if(!d||d.status==='not_configured')return 'Whale 旧上传样本：尚未核查';if(d.status==='invalid_evidence')return 'Whale 旧上传样本：核查记录不可用';const n=Number(d.readable_versions)||0,b=Number(d.raw_hash_mismatches)||0;return `Whale 旧上传样本：${fmt(n)} 条可读${b?`，${fmt(b)} 条待对账`:''}${d.stale?'（上次核查已超过一天）':''}`;}
async function grLoadHistory(next=false){const p=grHistoryParams(),filters=p.toString();if(!next||filters!==grHistoryFilters){grHistoryCursor='';grHistoryPage=1;grHistoryFilters=filters;}else if(grHistoryNext){grHistoryCursor=grHistoryNext;grHistoryPage++;}if(grHistoryCursor)p.set('cursor',grHistoryCursor);$('grHistoryMeta').textContent='正在读取已保存的数据…';$('grHistoryRows').innerHTML='<div class="gr-empty">读取中…</div>';try{const payload=await grApi('/v1/google/legacy-observations?'+p),d=payload.data||{},rows=d.requests||[];grHistoryRows=rows;grHistoryNext=d.next_cursor||'';$('grHistoryMeta').innerHTML=`<span class="gr-chip">真实历史记录</span><span>第 ${grHistoryPage} 页 · ${fmt(rows.length)} 次请求</span><span>生成 ${esc(time(d.generated_at))}</span><span>${esc(grDeliveryLabel(d.delivery_summary))}</span><span>筛选：${esc(filters||'全部')}</span>`;$('grHistoryRows').innerHTML=rows.length?rows.map(grHistoryCard).join(''):'<div class="gr-empty">当前筛选没有公开历史记录；表示未覆盖，不代表 0 次搜索。</div>';$('grHistoryExportJson').disabled=!rows.length;$('grHistoryExportCsv').disabled=!rows.length;$('grHistoryPager').innerHTML=d.has_more?'<button type="button" class="mini secondary" id="grHistoryNext">下一页</button>':'';$('grHistoryDetail').innerHTML='';}catch(error){$('grHistoryMeta').textContent='读取失败';$('grHistoryRows').innerHTML=`<div class="gr-callout gr-error">${esc(grErrorText(error))}</div>`;$('grHistoryPager').innerHTML='';}}
async function grLoadRequest(id){$('grHistoryDetail').innerHTML='<div class="gr-empty">正在读取完整请求…</div>';try{const payload=await grApi('/v1/google/legacy-analysis/requests/'+encodeURIComponent(id)),row=payload.data?.request;if(!row)throw Error('请求详情不可用');$('grHistoryDetail').innerHTML=`<div class="gr-evidence"><div class="gr-toolbar"><h3>请求详情 · ${esc(id)}</h3><button type="button" class="gr-link" data-gr-close-request>收起</button></div>${grHistoryCard(row)}<p class="help">原始字段状态：${esc(JSON.stringify(row.field_status))}。${esc((payload.data?.limitations||[]).join(' '))}</p><div class="gr-history-items">${(row.items||[]).map(grHistoryItem).join('')}</div></div>`;$('grHistoryDetail').scrollIntoView({block:'start'});}catch(error){$('grHistoryDetail').innerHTML=`<div class="gr-callout gr-error">${esc(grErrorText(error))}</div>`;}}
function grSourceReport(d,source){const n=d.request_status||{},t=d.totals||{},news=source==='news';const cards=news?[[n.total,'请求数'],[t.records,'新闻记录'],[t.resolved_links,'已解析链接'],[t.unresolved_links,'未解析链接'],[t.duplicate_url_records,'重复 URL 记录']]:[[n.total,'话题请求'],[t.topics,'话题记录'],[t.articles,'相关报道'],[t.traffic_label_provided,'有原始流量标记']];const rows=news?d.breakdown?.publishers:d.breakdown?.topics;return `<div class="gr-meta"><span class="gr-chip">来源：${news?'Google News RSS':'Google Trending Now RSS'}</span><span>范围 ${grHistoryValue(d.observed_from)} – ${grHistoryValue(d.observed_to)} UTC</span><span>生成 ${esc(time(d.generated_at))}</span><span>投影 ${fmt(d.projection?.indexed)} / ${fmt(d.projection?.source_total)} 次请求</span></div><div class="product-statline">${cards.map(([v,label])=>`<div><strong>${v==null?'未知':fmt(v)}</strong><small>${label}</small></div>`).join('')}</div><p class="help">成功 ${fmt(n.results)} / 空结果 ${fmt(n.empty)} / 失败 ${fmt(n.failed)}；统计只含当前保存的公开历史记录。${d.projection?.pending?'仍有 '+fmt(d.projection.pending)+' 次未投影。':''}</p>${news?`<p class="help">有明确发布时间 ${fmt(t.published_at_provided)} / ${fmt(t.records)}；重复 URL 记录 ${fmt(t.duplicate_url_records)} / ${fmt(t.records)}。未解析链接不能归为出版者域名。</p>`:`<p class="help">原始流量标记 ${fmt(t.traffic_label_provided)} / ${fmt(t.topics)}。不计算历史热度增幅或绝对搜索量。</p>`}<h3>${news?'发布者分布':'话题出现次数'}</h3>${productTable([news?'发布者':'话题',news?'记录数':'出现次数'],(rows||[]).map(x=>`<tr><td>${esc(x.label)}</td><td>${fmt(news?x.records:x.observations)}</td></tr>`))}${news?'':`<h3>原始流量标记</h3>${productTable(['标记','话题数'],(d.breakdown?.traffic_labels||[]).map(x=>`<tr><td>${esc(x.label)}</td><td>${fmt(x.topics)}</td></tr>`))}`}<p class="help">${esc((d.limitations||[]).join(' '))}</p>`;}
async function grLoadSourceAnalysis(source){const id=source==='news'?'grNewsReport':'grTrendsReport',target=$(id);target.innerHTML='<div class="gr-empty">正在统计已保存的数据…</div>';try{const payload=await grApi('/v1/google/legacy-analysis/'+source);target.innerHTML=grSourceReport(payload.data||{},source);}catch(error){target.innerHTML=`<div class="gr-callout gr-error">${esc(grErrorText(error))}</div>`;}}
function grTab(name){
  for(const key of grTabNames){
    const tab=$('grTab'+key),panel=$('grPanel'+key),selected=key===name;
    panel.hidden=!selected;tab.setAttribute('aria-selected',String(selected));tab.tabIndex=selected?0:-1;
  }
  if(name==='History')return grLoadHistory();
  if(name==='Artifacts')return grLoadArtifacts();
}
function grSelectedTab(){return grTabNames.find(key=>$('grTab'+key).getAttribute('aria-selected')==='true');}

async function loadGoogleResearch(force=false){
  if(grState.loaded&&!force)return;
  grSetAccess('正在确认登录','loading');
  try{await grLoadStatus();grState.loaded=true;}
  catch(error){
    grState.loaded=false;
    if($('researchView').dataset.session==='signed-out')return;
    grSetAccess('研究空间暂不可用','blocked');
    notice(grErrorText(error),true);
    return;
  }
  await grTab(grSelectedTab())?.catch(error=>notice(grErrorText(error),true));
}
$('grRefreshAll').onclick=()=>loadGoogleResearch(true);
$('grRefreshStatus').onclick=()=>grLoadStatus().catch(error=>notice(grErrorText(error),true));
$('grHistoryExportJson').onclick=()=>saveBlob(new Blob([JSON.stringify({filters:grHistoryFilters,generated_at:new Date().toISOString(),requests:grHistoryRows},null,2)],{type:'application/json'}),'google-history-page.json');
$('grHistoryExportCsv').onclick=()=>{const generated=new Date().toISOString(),head=['query','source','request_id','request_status','completed_at_utc','country','language','device','page','cache_status','kind','url_or_topic','organic_position','source_absolute_rank','feed_position','title','snippet','publisher','publisher_url','link_status','traffic_label','field_status','filters','provenance','generated_at_utc'];const present=v=>v==null||v===''?'未知':String(v);const quote=v=>{let t=present(v);if(/^[=+@-]/.test(t.trimStart()))t="'"+t;return '"'+t.replaceAll('"','""')+'"';};const rows=[];for(const r of grHistoryRows){const c=r.query_conditions||{},base=[r.query,r.source,r.request_id,r.availability==='source_error'?'源请求失败':r.classification,r.completed_at,c.country_code,c.language_code,c.device,c.page,r.cache_status];const tail=[JSON.stringify(r.field_status||{}),grHistoryFilters,r.provenance,generated];if(!(r.items||[]).length)rows.push([...base,'无结果','未知','未知','未知','未知','未知','未知','未知','未知','未知','未知',...tail]);for(const i of r.items||[]){rows.push([...base,i.kind,i.url||i.topic,i.organic_position,i.source_absolute_rank,i.feed_position,i.title,i.snippet,i.publisher,i.publisher_url,i.link_status,i.approx_traffic_label,...tail]);for(const article of i.articles||[])rows.push([...base,'related_article',article.url,null,null,i.feed_position,article.title,null,article.publisher,null,null,i.approx_traffic_label,...tail]);}}const csv=[head.map(quote).join(','),...rows.map(r=>r.map(quote).join(','))].join('\r\n');saveBlob(new Blob(['\ufeff'+csv],{type:'text/csv;charset=utf-8'}),'google-history-page.csv');};
$('grHistoryFilters').onsubmit=event=>{event.preventDefault();grLoadHistory().catch(error=>notice(grErrorText(error),true));};
$('grHistorySource').onchange=()=>grLoadHistory().catch(error=>notice(grErrorText(error),true));
$('grHistoryPager').onclick=event=>{if(event.target.closest('#grHistoryNext'))grLoadHistory(true).catch(error=>notice(grErrorText(error),true));};
$('grRefreshNews').onclick=()=>grLoadSourceAnalysis('news').catch(error=>notice(grErrorText(error),true));
$('grRefreshTrends').onclick=()=>grLoadSourceAnalysis('trends').catch(error=>notice(grErrorText(error),true));
$('grRefreshArtifacts').onclick=()=>grLoadArtifacts().catch(error=>notice(grErrorText(error),true));
$('grRefreshOps').onclick=()=>grLoadOps().catch(error=>notice(grErrorText(error),true));
$('grCompareForm').onsubmit=event=>grRunCompare(event).catch(error=>notice(grErrorText(error),true));
$('grExportScope').onclick=()=>grExportScope().catch(error=>notice(grErrorText(error),true));
for(const key of grTabNames)$('grTab'+key).onclick=()=>grTab(key)?.catch(error=>notice(grErrorText(error),true));
for(const [key,load] of [['News',()=>grLoadSourceAnalysis('news')],['Trends',()=>grLoadSourceAnalysis('trends')],['Ops',grLoadOps]]){
  const panel=$('grPanel'+key);
  panel.addEventListener('toggle',()=>{if(panel.open)load().catch(error=>notice(grErrorText(error),true));});
}

document.querySelector('.gr-tabs').addEventListener('keydown',event=>{const tabs=[...event.currentTarget.querySelectorAll('[role=tab]')],index=tabs.indexOf(document.activeElement);if(index<0||!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();const next=event.key==='Home'?0:event.key==='End'?tabs.length-1:(index+(event.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;tabs[next].focus();tabs[next].click();});
$('researchView').addEventListener('click',event=>{const evidence=event.target.closest('[data-gr-evidence]'),pages=event.target.closest('[data-gr-pages]'),download=event.target.closest('[data-gr-download]'),report=event.target.closest('[data-gr-report]'),open=event.target.closest('[data-gr-open-report]');const request=event.target.closest('[data-gr-request]');if(request)grLoadRequest(request.dataset.grRequest);else if(event.target.closest('[data-gr-close-request]'))$('grHistoryDetail').innerHTML='';else if(evidence)grLoadEvidence(evidence.dataset.grEvidence);else if(pages)grLoadPages(pages.dataset.grPages);else if(download)grDownloadExport(download.dataset.grDownload);else if(report)grCreateReport(report.dataset.grReport);else if(open)grOpenReport(open.dataset.grOpenReport);else if(event.target.closest('[data-gr-close-evidence]'))$('grEvidenceResult').innerHTML='';else if(event.target.closest('[data-gr-close-report]'))$('grReportDetail').innerHTML='';});
grDefaultWindow();
'''


def section(*, site_session=False):
    html = SECTION.replace("__REFRESH__", icon("refresh"))
    if site_session:
        html = (html.replace('data-auth="account"', 'data-auth="site"', 1)
                .replace('href="/api/account/google/start?return=research"', 'href="/_access/login"', 1)
                .replace('>使用 Google 登录</a>', '>重新登录</a>', 1)
                .replace('id="grExportScope" type=', 'id="grExportScope" hidden type=', 1))
    return html


def extend(page: str) -> str:
    page = page.replace("</style>", CSS + "</style>", 1)
    nav = ('<a href="#research" data-view="research"><span class="nav-icon" '
           'aria-hidden="true">' + icon("analysis") + '</span>搜索研究</a>')
    marker = '<a href="#analysis" data-view="analysis">'
    if marker in page:
        page = page.replace(marker, nav + marker, 1)
    page = page.replace(
        '<footer class="foot" id="updated">',
        section(site_session=True)
        + '<footer class="foot" id="updated">',
        1,
    )
    old_views = "['overview','create','tasks','results','whale','settings','analysis','monitors','api']"
    new_views = old_views[:-1] + ",'research']"
    page = page.replace(old_views, new_views)
    page = page.replace(
        "analysis:'搜索分析',monitors:'关键词监测'",
        "analysis:'搜索分析',research:'搜索研究',monitors:'关键词监测'",
        1,
    )
    page = page.replace(
        "analysis:'从历史结果中找到变化',monitors:",
        "analysis:'从历史结果中找到变化',research:'查历史结果、对比排名、查看证据',monitors:",
        1,
    )
    marker = "window.addEventListener('hashchange',showView);showView();setInterval(refreshView,10000);"
    hook = ("productViews.push('research');\n"
            "const grOriginalLoadProductView=loadProductView;loadProductView=async function(){await grOriginalLoadProductView();if(view==='research')await loadGoogleResearch();};\n")
    page = page.replace(marker, JS + hook + marker, 1)
    return page
