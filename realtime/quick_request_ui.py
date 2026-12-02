"""Guided data requests with source-aware inputs and public history reads."""
SECTION = '''<section id="apiView" hidden data-screen-label="快速请求">
<div class="panel quick-panel"><div class="product-panel-head"><h2>快速请求</h2><p>选择要获取的数据，设置条件，在这里查看并下载。</p></div>
<div class="quick-modes" role="group" aria-label="选择请求方式"><button type="button" data-quick-mode="live" aria-pressed="true">采集新数据<span>单个或多个关键词，组合来源</span></button><button type="button" data-quick-mode="history" aria-pressed="false">查找历史数据<span>筛选已保存的公开请求</span></button><button type="button" data-quick-mode="record" aria-pressed="false">按请求 ID 读取<span>读取完整记录与来源字段</span></button></div>
<ol class="quick-steps" aria-label="请求流程"><li data-quick-step="1" aria-current="step">1 设置请求</li><li data-quick-step="2">2 获取数据</li><li data-quick-step="3">3 查看结果</li><li data-quick-step="4">4 下载数据</li></ol>
<form id="quickForm">
<div data-quick-pane="live"><fieldset class="quick-sources"><legend>数据来源 <span class="help">可多选</span></legend><div class="quick-source-grid">
<label><input type="checkbox" name="quickSources" value="google_web" checked><span><strong>Google 网页</strong><small>标题、链接、摘要、自然排名</small></span></label><label><input type="checkbox" name="quickSources" value="google_news"><span><strong>Google 新闻</strong><small>新闻标题、发布方、时间与链接</small></span></label><label><input type="checkbox" name="quickSources" value="google_images"><span><strong>Google 图片</strong><small>图片链接、来源页、尺寸与顺序</small></span></label><label><input type="checkbox" name="quickSources" value="google_trends"><span><strong>Google 趋势</strong><small>关键词曲线或地区热榜</small></span></label>
</div></fieldset><div class="quick-input-grid"><label id="quickQueryLabel">关键词 <span class="help">每行一个，支持批量</span><textarea id="quickQuery" rows="3" maxlength="6200" placeholder="sodium ion battery research&#10;solid state battery" required></textarea></label><div class="quick-locale"><label>地区<select id="quickRegion"></select></label><label>语言<select id="quickLanguage"><option value="en">英语</option><option value="zh">中文</option></select></label></div></div>
<div id="quickTrendsOptions" class="quick-grid" hidden><label for="quickTrendsMode">趋势模式<select id="quickTrendsMode"><option value="keyword">关键词趋势</option><option value="regional_hotlist">地区热榜</option></select></label><label for="quickTrendsTime">趋势时间范围<select id="quickTrendsTime"><option value="today 3-m">近 3 个月</option><option value="now 7-d">近 7 天</option><option value="today 1-m">近 1 个月</option><option value="today 12-m">近 12 个月</option><option value="today 5-y">近 5 年</option></select></label></div><p id="quickSourceHelp" class="help"></p>
<details id="quickWebOptions" class="quick-options"><summary>网页搜索条件 <span class="help">指定网站、精确短语、排除词、文件类型</span></summary><div class="quick-grid"><label>只搜索此网站<input id="quickSite" placeholder="例如：nature.com" maxlength="200"></label><label>必须包含的完整短语<input id="quickPhrase" placeholder="例如：sodium ion" maxlength="150"></label><label>排除词 <span class="help">用空格分隔</span><input id="quickExclude" placeholder="例如：jobs recruitment" maxlength="150"></label><label>文件类型<select id="quickFile"><option value="">不限</option><option value="pdf">PDF</option><option value="docx">Word（DOCX）</option><option value="xlsx">Excel（XLSX）</option><option value="pptx">PowerPoint（PPTX）</option></select></label><label>网页日期晚于<input id="quickWebAfter" type="date"></label><label>网页日期早于<input id="quickWebBefore" type="date"></label></div><p class="help">这些条件会拼成 Google 搜索语法，仅用于网页来源；其他来源使用原关键词。匹配范围由上游搜索决定。</p></details>
</div>
<div data-quick-pane="history" hidden><p class="help">读取已保存的公开数据，不启动新采集。时间条件按采集完成时间筛选。</p><div class="quick-grid"><label>关键词<input id="quickHistoryQuery" maxlength="300" placeholder="留空查看全部关键词"></label><label>匹配方式<select id="quickMatch"><option value="contains">包含关键词</option><option value="exact">完整匹配查询词</option></select></label><label>数据来源<select id="quickHistorySource"><option value="">全部来源</option><option value="google_web">Google 网页</option><option value="google_news">Google 新闻</option><option value="google_images">Google 图片</option><option value="google_trends">Google 当前热搜</option></select></label><label>结果网站域名<input id="quickDomain" placeholder="例如：nature.com" maxlength="253"></label><label>采集开始日期<input id="quickFrom" type="date"></label><label>采集结束日期<input id="quickTo" type="date"></label><label>地区<select id="quickHistoryRegion"></select></label><label>语言<select id="quickHistoryLanguage"><option value="">全部语言</option><option value="en">英语</option><option value="zh">中文</option></select></label><label>请求状态<select id="quickClassification"><option value="">全部状态</option><option value="results">有结果</option><option value="empty">无结果</option><option value="error">错误（error）</option><option value="timeout">超时</option><option value="captcha">验证码</option><option value="rate_limited">请求受限</option><option value="http_error">HTTP 错误</option><option value="parse_error">解析错误</option><option value="transport_error">连接错误</option><option value="service_error">服务错误</option><option value="unknown">未知</option></select></label><label>每页请求数<select id="quickLimit"><option value="5">5 个请求</option><option value="10">10 个请求</option><option value="20">20 个请求</option><option value="50">50 个请求</option></select></label></div><details class="quick-options"><summary>更多历史筛选</summary><div class="quick-grid"><label>已保存的设备信息<select id="quickDevice"><option value="">全部设备</option><option value="desktop">桌面</option><option value="mobile">移动端</option><option value="unknown">未知 / 未记录</option></select></label><label>请求页码<input id="quickPage" type="number" min="1" max="100" placeholder="不限"></label><label>新增链接条件<select id="quickNewOnly"><option value="false">全部请求</option><option value="true">仅曾贡献新增链接的请求</option></select></label></div><p class="help">新增条件筛选的是请求；返回和下载仍保留该请求的全部结果，不只包含新链接。</p></details></div>
<div data-quick-pane="record" hidden><label>公开请求 ID<input id="quickRecordId" maxlength="36" placeholder="粘贴请求的 UUID，例如 xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"></label><p class="help">读取该请求的完整结果、热搜话题、富结果和原始来源字段。其他客户的私有请求不在此开放。</p></div>
<div class="quick-summary"><div><strong id="quickPlan">正在读取可用选项…</strong><p id="quickPlanDetail" class="help"></p></div><button id="quickSubmit" type="submit">获取数据</button></div>
<details class="quick-options"><summary>查看本次请求参数</summary><pre id="quickPreview" class="product-code"></pre></details>
</form>
<section id="quickLiveProgress" class="quick-live-progress" hidden aria-labelledby="quickLiveTitle"><h3 id="quickLiveTitle" role="status"></h3><div id="quickLiveBody"></div><p id="quickLiveError" role="alert" hidden></p></section><p id="quickStatus" class="quick-status" role="status" aria-live="polite">选择请求方式，填写条件后获取数据。</p><div class="product-row"><button id="quickContinue" type="button" class="secondary" hidden>继续查看进度</button><button id="quickCancel" type="button" class="secondary" hidden>停止剩余请求</button></div><div id="quickQueue" class="quick-queue" hidden></div>
<div id="quickOutput" hidden><div class="section-head"><h3 id="quickResultTitle">本次结果</h3><span id="quickResultMeta" class="help"></span></div><div class="quick-result-tools"><label>查看内容<select id="quickResultSection"><option value="all">全部数据</option><option value="items">结果记录</option><option value="topics">热搜话题</option><option value="features">富结果（上游返回时）</option></select></label><span class="help">下载始终保留完整字段，不受预览选项影响。</span></div><div id="quickResults"></div><button id="quickMore" type="button" class="secondary" hidden>下一页历史请求</button><details><summary>查看完整响应 JSON</summary><pre id="quickRaw" class="product-code"></pre></details></div>
</div>
<details class="panel"><summary>支持哪些数据？</summary><div class="quick-capabilities"><div><h3>已接通</h3><p>网页、新闻、图片、当前热搜；公开历史筛选、按 ID 读取、CSV / JSONL 完整导出。</p><p>网页默认尝试前 11 页，最多交付 100 个去重链接；图片最多 20 项。新闻和热搜按上游 RSS 返回，实际数量以响应为准。</p><p>标题、摘要、链接、来源、时间和原始字段随结果保留；富结果仅在上游返回时提供，不保证每次出现。</p></div><div><h3>其他数据能力</h3><p id="quickMapsCapability">Google Maps：正在检查可用状态…</p><p>关键词历史热度、绝对搜索量、AI 答案：尚未开放。</p><p>设备选择、城市定位、自定义翻页深度：当前搜索接口不支持。图片不下载原文件；新闻列表顺序不作为自然排名。</p></div></div><details><summary>完整字段目录</summary><pre id="quickFieldsCatalog" class="product-code">正在读取…</pre></details></details>
<details class="panel"><summary>开发者接口文档</summary><p class="help">查看数据接口、参数和字段定义。当前页面无需填写 API 密钥。</p><a href="/v1/openapi.json?catalog=data" target="_blank" rel="noopener">打开数据接口文档</a></details>
</section>'''
CSS = '''
.quick-panel{min-width:0}.quick-modes{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:20px 0}.quick-modes button{text-align:left;background:#fff;color:var(--text);border:1px solid var(--line);padding:14px 16px;white-space:normal}.quick-modes button span{display:block;color:var(--muted);font-size:12px;font-weight:400;margin-top:5px}.quick-modes button[aria-pressed=true]{border-color:#1a73e8;background:#f4f8ff;color:#1967d2}.quick-steps{display:flex;gap:8px;list-style:none;padding:0;margin:22px 0;flex-wrap:wrap}.quick-steps li{padding:7px 12px;background:#f1f3f4;color:var(--muted);border-radius:7px;font-size:12px}.quick-steps li[aria-current=step]{background:#e8f0fe;color:#1967d2;font-weight:600}.quick-sources{border:0;padding:0;margin:0 0 18px;min-width:0}.quick-sources legend{font-weight:600;font-size:13px;margin-bottom:10px}.quick-source-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}.quick-source-grid label{display:flex;gap:9px;align-items:flex-start;border:1px solid var(--line);border-radius:8px;padding:12px;cursor:pointer;min-width:0}.quick-source-grid label:has(input:checked){border-color:#1a73e8;background:#f8faff}.quick-source-grid input{width:16px;min-height:0;height:16px;margin:2px 0 0;accent-color:#1a73e8;flex-shrink:0}.quick-source-grid strong{font-size:13px}.quick-source-grid small{display:block;color:var(--muted);font-size:11px;line-height:1.6;margin-top:5px;font-weight:400}.quick-input-grid{display:grid;grid-template-columns:2fr 1fr;gap:18px}.quick-locale{align-items:start}.quick-locale,.quick-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.quick-panel label{font-size:13px}.quick-panel label:not(.quick-source-grid label){display:grid;gap:7px}.quick-panel textarea{resize:vertical;min-height:110px;font:inherit;padding:12px;border:1px solid var(--line);border-radius:8px;width:100%;box-sizing:border-box}.quick-options{margin:16px 0}.quick-options>.quick-grid{margin-top:16px}.quick-options summary{font-size:13px}.quick-summary{display:flex;justify-content:space-between;gap:18px;align-items:center;border-top:1px solid var(--line);margin-top:22px;padding-top:20px}.quick-summary strong{font-size:13px}.quick-summary p{margin:5px 0 0}.quick-summary button{flex-shrink:0}.quick-status{color:var(--muted);font-size:13px;margin:20px 0;overflow-wrap:anywhere}.quick-status[data-error=true]{color:var(--red)}.quick-row{padding:14px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}.quick-row h4{font-size:14px;margin:0 0 5px}.quick-row p{margin:5px 0;color:var(--muted);font-size:12px}.quick-record{border:1px solid var(--line);padding:18px;border-radius:9px;margin:16px 0;min-width:0;overflow-wrap:anywhere}.quick-record h3{font-size:15px;margin:0 0 8px}.quick-record-meta{font-size:11px;color:var(--muted);margin:8px 0 16px}.quick-download{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:18px 0 0}.quick-result-tools{display:flex;gap:14px;align-items:end;flex-wrap:wrap}.quick-result-tools label{min-width:180px}.quick-queue{font-size:12px;line-height:1.8;color:var(--muted);padding:12px 0}.quick-queue>div{overflow-wrap:anywhere}.quick-capabilities{display:grid;grid-template-columns:1fr 1fr;gap:24px;margin-top:20px;font-size:12px;line-height:1.8;color:var(--muted)}.quick-capabilities h3{font-size:14px;color:var(--text)}#quickOutput{margin-top:24px}#quickPreview,.quick-record pre,#quickRaw,#quickFieldsCatalog{max-height:320px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
@media(max-width:1050px){.quick-source-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:760px){.quick-modes{grid-template-columns:1fr}.quick-modes button{padding:11px 13px}.quick-modes button span{display:inline;margin-left:9px;font-size:11px}.quick-input-grid,.quick-grid,.quick-capabilities{grid-template-columns:1fr}.quick-summary{align-items:stretch;flex-direction:column}.quick-summary button{width:100%}.quick-steps{gap:5px}.quick-steps li{padding:6px 8px;font-size:10px}.quick-source-grid label{padding:10px}.quick-record{padding:13px}.quick-download button{flex:1}.quick-locale{gap:10px}}
'''
QUICK_LIVE_CSS = '''
.quick-live-progress{margin:18px 0;padding:17px 20px;border:1px solid #dfe7e2;border-radius:12px;background:#fff;overflow-wrap:anywhere}
.quick-live-progress h3{font-size:17px;margin:0 0 6px}.quick-live-description{color:#4e5b54;margin:0 0 14px}
.quick-live-progress:not([hidden])~#sfRequestProgress{display:none}
.quick-live-steps{display:flex;flex-wrap:wrap;gap:6px;padding:0;margin:0 0 13px;list-style:none}
.quick-live-steps li{background:#f2f5f3;color:#4e5b54;border-radius:4px;padding:4px 8px;font-size:12px}
.quick-live-steps [aria-current=step]{color:#14583e;background:#e2efe8;font-weight:700}
.quick-live-metrics{display:flex;gap:10px 23px;flex-wrap:wrap;margin:0 0 14px}
.quick-live-metrics dt{font-size:12px;color:#4e5b54}.quick-live-metrics dd{margin:2px 0 0;font-weight:650;font-size:13px}
.quick-live-pages{display:grid;gap:5px;font-size:13px;margin:0 0 12px}.quick-live-pages progress{width:min(100%,340px);accent-color:#176043}
.quick-live-entries{padding-left:19px;margin:6px 0 0;font-size:13px}.quick-live-entries li{margin:5px 0}.quick-live-entries strong{font-size:12px;color:#4e5b54;margin-left:8px}
#quickLiveError{color:#9c2722;margin:9px 0 0}
@media(max-width:430px){.quick-live-progress{padding:13px}.quick-live-entries strong{display:block;margin:2px 0 0}}
'''

JS = r'''
let quickMode='live',quickRun=null,quickTimer=null,quickBusy=false,quickWorking=false,quickRecords=[],quickHistoryPayload=null,quickCursor=null,quickCatalog=null,quickCatalogLoading=false;
const quickLabels={google_web:'Google 网页',google_news:'Google 新闻',google_images:'Google 图片',google_trends:'Google 趋势'};
try{quickRun=JSON.parse(sessionStorage.getItem('searchflowQuickRunV2')||'null')}catch{}
$('quickHistoryRegion').add(new Option('全部地区',''));
for(const x of ['US','GB','SG','HK','TW','CN','JP','DE','FR','IN','AU','CA','BR','KR']){ $('quickRegion').add(new Option(regionNames[x]||x,x));$('quickHistoryRegion').add(new Option(regionNames[x]||x,x)); }
function qSave(){try{sessionStorage.setItem('searchflowQuickRunV2',JSON.stringify(quickRun))}catch{}}
function qStep(n){document.querySelectorAll('[data-quick-step]').forEach(x=>{if(Number(x.dataset.quickStep)===n)x.setAttribute('aria-current','step');else x.removeAttribute('aria-current')})}
function qMsg(s,e=false){const status=$('quickStatus');if(status.textContent!==s)status.textContent=s;status.dataset.error=String(e);const detail=$('quickLiveError');if(detail){detail.hidden=!e;detail.textContent=e?s:''}}
function qSources(){return [...document.querySelectorAll('input[name=quickSources]:checked')].map(x=>x.value)}
function qStoppableEntry(){return quickRun?.entries.find(e=>['submitting','queued','running'].includes(e.status))}
function qControls(v){quickBusy=v;$('quickSubmit').disabled=v;$('quickSubmit').textContent=v?'正在获取…':'获取数据';for(const x of document.querySelectorAll('#quickForm input,#quickForm select,#quickForm textarea,[data-quick-mode]'))x.disabled=v;$('quickMore').disabled=v;$('quickCancel').hidden=!(quickMode==='live'&&((v&&quickRun&&!quickRun.stopped)||qStoppableEntry()));if(!v)qPreview() }
function qTrendsMode(){return $('quickTrendsMode').value||'keyword'}
function qSearches(){const sources=qSources(),queries=[...new Set($('quickQuery').value.split(/\n/).map(x=>x.trim()).filter(Boolean))];let searches=[];for(const source of sources){for(const query of source==='google_trends'&&qTrendsMode()==='regional_hotlist'?['current trends']:queries){let q=query;if(source==='google_web'){const site=$('quickSite').value.trim(),phrase=$('quickPhrase').value.trim(),exclude=$('quickExclude').value.trim(),file=$('quickFile').value;if(site)q+=' site:'+site;if(phrase)q+=' "'+phrase.replace(/"/g,'')+'"';if(exclude)q+=' '+exclude.split(/\s+/).map(x=>'-'+x.replace(/^-+/, '')).join(' ');if(file)q+=' filetype:'+file;if($('quickWebAfter').value)q+=' after:'+$('quickWebAfter').value;if($('quickWebBefore').value)q+=' before:'+$('quickWebBefore').value;}searches.push({query:q,source,region:$('quickRegion').value,language:$('quickLanguage').value,...(source==='google_trends'?{trends_mode:qTrendsMode(),...(qTrendsMode()==='keyword'?{trends_time_range:$('quickTrendsTime').value||'today 3-m'}:{})}:source==='google_web'?{max_items:100}:{})})}}return searches}
function qHistoryPayload(){const p={};for(const [k,id] of [['query','quickHistoryQuery'],['query_match','quickMatch'],['source','quickHistorySource'],['domain','quickDomain'],['country','quickHistoryRegion'],['language','quickHistoryLanguage'],['classification','quickClassification'],['limit','quickLimit'],['device','quickDevice'],['page','quickPage'],['new_only','quickNewOnly']]){const v=$(id).value.trim();if(v)p[k]=v}if($('quickFrom').value)p.from=$('quickFrom').value+'T00:00:00Z';if($('quickTo').value){const d=new Date($('quickTo').value+'T00:00:00Z');d.setUTCDate(d.getUTCDate()+1);p.to=d.toISOString()}return p}
function qPreview(){$('quickWebOptions').hidden=!qSources().includes('google_web');$('quickTrendsOptions').hidden=!qSources().includes('google_trends');$('quickTrendsTime').disabled=qTrendsMode()!=='keyword'||quickBusy;const searches=qSearches(),trends=qSources().length===1&&qSources()[0]==='google_trends'&&qTrendsMode()==='regional_hotlist';$('quickQuery').required=quickMode==='live'&&!trends;$('quickQueryLabel').hidden=trends;$('quickRecordId').required=quickMode==='record';$('quickQuery').disabled=trends||quickBusy;const data=quickMode==='live'?{searches}:quickMode==='history'?qHistoryPayload():{request_id:$('quickRecordId').value.trim()};$('quickPreview').textContent=JSON.stringify(data,null,2);$('quickPlan').textContent=quickMode==='live'?`${searches.length} 个搜索请求 · 每批最多 20 个`:quickMode==='history'?`每页 ${$('quickLimit').value} 个公开请求`:'读取 1 个完整公开请求';$('quickPlanDetail').textContent=quickMode==='live'?'逐项获取，每个成功请求使用 1 次额度；页面保持打开，刷新可恢复。':quickMode==='history'?'只读已有数据；日期按 UTC 采集完成时间筛选，含结束日。':'支持完整记录、结果、热搜话题及富结果预览。';$('quickSourceHelp').textContent=qSources().includes('google_trends')?(qTrendsMode()==='keyword'?'关键词趋势返回指定时间范围的 0–100 相对热度，不是搜索次数。':'地区热榜不按关键词筛选。'):'网页默认尝试前 11 页，最多交付 100 个去重链接；失败页与截止原因保留。'}
async function qApi(path,payload,extra={}){const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),30000);try{const r=await fetch('/api/quick-request'+path,{method:payload===undefined?'GET':'POST',credentials:'same-origin',signal:controller.signal,headers:{'X-SearchFlow-Quick':'1',...(payload===undefined?{}:{'Content-Type':'application/json'}),...extra},...(payload===undefined?{}:{body:JSON.stringify(payload)})});const d=await r.json();if(!r.ok){const e=Error(d.error||'请求失败');e.code=d.code;throw e}return d}catch(e){if(e.name==='AbortError')throw Error('等待响应超时，请继续查看进度。');throw e}finally{clearTimeout(timer)}}
function qDuration(seconds){
 if(!Number.isFinite(seconds))return '—';
 const whole=Math.max(0,Math.round(seconds));
 if(whole<60)return whole+' 秒';
 return Math.floor(whole/60)+' 分 '+(whole%60)+' 秒';
}
function qLiveStage(entry){
 if(entry.status==='pending')return ['待提交','等待上一笔任务结束后提交。',0];
 if(entry.status==='queued')return entry.server?.started_at
  ? ['已获得采集位','正在向数据中台提交任务。',1]
  : ['正在排队','后台等待可用采集位。',0];
 if(entry.status==='succeeded')return ['结果已就绪','可查看或下载本次结果。',4];
 if(entry.status==='failed')return ['采集失败',entry.error||'查看任务错误后可重新提交。',0];
 if(entry.status==='cancelled'||entry.status==='stopped')return ['已停止',entry.status==='cancelled'?'后台任务已取消。':'这一项未提交。',0];
 if(entry.status!=='running')return ['正在提交','正在请求后台受理。',0];
 const stage=entry.server?.response?.stage;
 return ({
  submitted_to_middle:['等待中台派单','任务已提交，等待中台下发采集任务。',1],
  switching_proxy:['正在切换采集通道','当前通道连接失败，系统正在换通道继续。',2],
  waiting_for_collection:['等待采集条件恢复','遇到限流或临时资源不足，系统将在允许时重试。',2],
  collection_failure_pending:['正在确认采集异常','系统正在处理本次上游失败。',2],
  ingest_pending:['正在写入数据中台','采集结果已整理，等待中台确认接收。',3],
  readback_pending:['正在核验中台结果','正在读回结果并校验，完成后即可下载。',3],
 })[stage]||['正在采集','后台正在访问来源并保存已返回的结果。',2];
}
function qRenderLiveProgress(){
 const panel=$('quickLiveProgress');
 if(!panel||!quickRun||quickMode!=='live')return;
 const entries=quickRun.entries;
 const active=entries.find(e=>['submitting','queued','running'].includes(e.status))||entries.find(e=>e.status==='pending');
 const entry=active||[...entries].reverse().find(e=>e.id)||entries[0];
 if(!entry)return;
 const i=entries.indexOf(entry);
 const [label,description,step]=qLiveStage(entry);
 const p=entry.server?.progress||{};
 const pages=p.web_pages,timing=p.recent_timing;
 const complete=entries.filter(e=>['succeeded','failed','cancelled','stopped'].includes(e.status)).length;
 const metrics=[];
 if(Number.isFinite(p.elapsed_seconds))metrics.push(['这笔已用时',qDuration(p.elapsed_seconds)]);
 if(entry.status==='queued'&&!entry.server?.started_at){
  if(Number.isInteger(p.queue_ahead))metrics.push(['前面等待',p.queue_ahead+' 笔同来源任务']);
  else metrics.push(['队列位置','该来源暂未返回']);
  if(timing){
   const elapsed=p.elapsed_seconds||0;
   if(p.queue_ahead===0&&timing.queue_p80>elapsed){
    metrics.push(['预计开始',qDuration(Math.max(0,timing.queue_p50-elapsed))+' 至 '+qDuration(timing.queue_p80-elapsed)+'后（近期估算）']);
   }else{
    metrics.push(['预计开始','暂无法可靠估计']);
   }
  }else metrics.push(['预计开始','样本不足，暂无法估计']);
 }
 if(Number.isFinite(p.running_seconds)&&entry.status==='running')metrics.push(['执行已用时',qDuration(p.running_seconds)]);
 if(entry.status==='running'&&timing&&Number.isFinite(p.running_seconds)){
  const left=timing.p80-p.running_seconds;
  metrics.push(['预计剩余',left>0
   ? qDuration(Math.max(0,timing.p50-p.running_seconds))+' 至 '+qDuration(left)+'（近期估算）'
   : '已超过近期常见耗时，暂无法估计']);
 }else if(entry.status==='running')metrics.push(['预计剩余','该来源暂无足够历史样本']);
 const retry=entry.server?.response?.retry_at;
 if(Number.isFinite(retry)&&retry>0&&entry.server?.response?.stage==='waiting_for_collection'){
  metrics.push(['最早重试',new Date(retry*1000).toLocaleTimeString('zh-CN',{hour12:false})]);
 }
 const title=active?`第 ${i+1} / ${entries.length} 笔 · ${label}`:`本批已结束 · ${complete} / ${entries.length} 笔已处理`;
 const titleNode=$('quickLiveTitle');
 if(titleNode.textContent!==title)titleNode.textContent=title;
 const pendingCopy=entry.status==='pending'?'等待上一笔任务结束后提交。':description;
 $('quickLiveBody').innerHTML=`<p class="quick-live-description">${esc(active?pendingCopy:label+' · '+pendingCopy)}</p>
 ${active?`<ol class="quick-live-steps" aria-label="当前任务步骤">${['排队受理','中台调度','采集来源','入库与核验','结果就绪'].map((x,j)=>`<li${j===step?' aria-current="step"':''}>${esc(x)}</li>`).join('')}</ol>`:''}
 ${metrics.length?`<dl class="quick-live-metrics">${metrics.map(([name,value])=>`<div><dt>${esc(name)}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>`:''}
 ${pages?`<div class="quick-live-pages"><span>网页已尝试 <strong>${pages.attempted} / ${pages.planned}</strong> 页 · ${pages.completed} 页返回结果或确认无结果</span><progress aria-label="已尝试网页数" value="${pages.attempted}" max="${pages.planned}"></progress></div>`:''}
 <ol class="quick-live-entries" aria-label="本批请求">${entries.map(e=>`<li><span>${esc(quickLabels[e.params.source]||e.params.source)} · ${esc(e.params.query)}</span><strong>${esc(e.status==='pending'?'待提交 · 等上一笔':qLiveStage(e)[0])}</strong></li>`).join('')}</ol>`;
 panel.hidden=false;
}
function qQueue(){if(!quickRun)return;qRenderLiveProgress();$('quickQueue').hidden=false;$('quickQueue').innerHTML=quickRun.entries.map((e,i)=>`<div>${i+1}. ${esc(quickLabels[e.params.source])} · ${esc(e.params.query)} · ${esc({pending:'待提交',submitting:'正在提交',queued:'排队中',running:'采集中',succeeded:'已完成',failed:'失败',cancelled:'已取消',stopped:'未执行'}[e.status]||e.status)}${e.error?'：'+esc(e.error):''}</div>`).join('')}
function qLink(url,label){const u=safeLink(typeof url==='string'?url:'');return u&&u!=='#'?`<a href="${u}" target="_blank" rel="noopener noreferrer">${esc(label||url)}</a>`:''}
function qTrendChart(topic){
 const series=topic.numeric_trend_series||topic.source_fields?.numeric_trend_series;
 if(!Array.isArray(series?.points))return '';
 if(!series.points.length)return '<p>上游未提供时间点。</p>';
 const points=series.points.map(point=>{
  const value=point?.value;
  const observed=point?.has_data!==false&&point?.hasData!==false&&Number.isFinite(value)&&value>=0&&value<=100;
  return {point,value:observed?value:null};
 });
 const runs=[];
 let run=[];
 for(const [index,{value}] of points.entries()){
  if(value===null){if(run.length)runs.push(run);run=[];continue}
  run.push([20+index*560/Math.max(1,points.length-1),180-value*1.6]);
 }
 if(run.length)runs.push(run);
 const marks=runs.map(segment=>segment.length===1
  ? `<circle cx="${segment[0][0]}" cy="${segment[0][1]}" r="2" fill="currentColor"/>`
  : `<polyline fill="none" stroke="currentColor" stroke-width="2" points="${segment.map(point=>point.join(',')).join(' ')}"/>`).join('');
 const chart=marks?`<svg role="img" aria-label="关键词相对热度曲线，缺失时段留空，逐点数值见下方表格" viewBox="0 0 600 210" style="display:block;width:100%;max-height:260px"><text x="0" y="22" fill="currentColor" font-size="12">100</text><text x="0" y="184" fill="currentColor" font-size="12">0</text>${marks}</svg>`:'<p class="help">此快照没有可用的热度指数。</p>';
 const missing=points.filter(row=>row.value===null).length;
 const rows=points.map(({point,value})=>`<tr><th scope="row">${esc(point?.timestamp||'未知')}</th><td>${value===null?'无数据':value}</td><td>${point?.is_partial?'是':'否'}</td></tr>`).join('');
 return `<figure><figcaption>${esc(series.query)} · ${esc(series.region)} · ${esc(series.time_range)} · ${points.length} 个时间点</figcaption>${chart}<p class="help">0–100 是相对热度指数。缺失时间点留空，尾部可能尚未完整。${missing?' 无数据 '+missing+' 个。':''}</p><details><summary>查看全部时间点</summary><div style="overflow:auto;max-height:320px" role="region" aria-label="关键词热度时间序列" tabindex="0"><table><caption>关键词热度时间序列</caption><thead><tr><th scope="col">UTC 时间</th><th scope="col">相对热度</th><th scope="col">尚未完整</th></tr></thead><tbody>${rows}</tbody></table></div></details></figure>`;
}

function qRender(){const section=$('quickResultSection').value;$('quickResults').innerHTML=quickRecords.map(({record:r,target:t},index)=>{const items=r.occurrences||[],topics=r.topics||[],features=r.field_adaptation?.features||[];let body='';if(section==='all'||section==='items')body+=items.slice(0,100).map((x,i)=>`<article class="quick-row"><h4>${i+1}. ${esc(x.title||x.source_fields?.title||'标题未提供')}</h4>${qLink(x.url?.original_url||x.image_url||x.source_fields?.image_url)}${x.source_page_url?'<p>来源网页：'+qLink(x.source_page_url)+'</p>':''}<p>${esc(x.snippet||x.source_fields?.snippet||'')}</p><p>${x.organic_position?'自然排名 '+esc(x.organic_position)+' · ':''}${x.width&&x.height?esc(x.width)+' × '+esc(x.height)+' · ':''}${esc(x.source_fields?.publisher||'')}</p></article>`).join('');if(section==='all'||section==='topics')body+=topics.slice(0,100).map(x=>`<article class="quick-row"><h4>${esc(x.topic||'话题未提供')}</h4><p>${esc(x.approx_traffic_label||'')}</p>${qTrendChart(x)}</article>`).join('');if(section==='all'||section==='features')body+=features.slice(0,100).map(x=>`<article class="quick-row"><h4>${esc(x.title||x.feature_type||'富结果')}</h4><pre class="product-code">${esc(JSON.stringify(x,null,2))}</pre></article>`).join('');return `<section class="quick-record"><h3>${esc(quickLabels[r.source]||r.source)} · ${esc(r.query||'未提供关键词')}</h3><p class="quick-record-meta">请求 ID：${esc(r.request_id)}<br>采集完成：${esc(time(r.completed_at))} · ${esc(r.classification||'未知状态')} · ${items.length} 条结果 / ${topics.length} 个话题 / ${features.length} 个富结果</p><details ${quickRecords.length===1&&items.length<=10?'open':''}><summary>查看${esc({all:'全部数据',items:'结果记录',topics:'热搜话题',features:'富结果'}[section])}</summary>${body||'<p class="help">所选内容没有记录。缺失字段不代表数值为零。</p>'}</details>${items.length>100||topics.length>100||features.length>100?'<p class="help">每类最多预览 100 条，下载包含完整记录。</p>':''}<div class="quick-download"><button type="button" class="secondary" data-quick-export="${index}" data-format="csv">下载 CSV</button><button type="button" class="secondary" data-quick-export="${index}" data-format="jsonl">下载 JSONL</button></div></section>`}).join('')||'<p class="product-empty">没有符合条件的数据，请调整筛选。</p>';$('quickRaw').textContent=JSON.stringify(quickRecords.map(x=>x.record),null,2);$('quickOutput').hidden=false;$('quickResultMeta').textContent=`已读取 ${quickRecords.length} 个请求；不代表全库总数`;$('quickMore').hidden=quickMode!=='history'||!quickCursor}
async function qReadEntry(e){if(quickRecords.some(x=>x.target.kind==='job'&&x.target.id===e.id))return;const r=await qApi('/'+e.id+'/data',undefined,{'X-Quick-Token':e.token});quickRecords.push({record:r,target:{kind:'job',id:e.id,token:e.token}});qRender()}
async function qStop(){
 clearTimeout(quickTimer);
 qControls(true);
 $('quickContinue').hidden=true;
 $('quickCancel').disabled=true;
 try{
  const e=qStoppableEntry();
  if(e){
   const d=e.id
    ? await qApi('/'+e.id+'/cancel',{}, {'X-Quick-Token':e.token})
    : await qApi('/cancel-submission',{}, {'Idempotency-Key':e.intent});
   e.id=d.id||e.id;
   e.token=d.token||e.token;
   e.status=d.status;
   qSave();
  }
  qSave();
  qQueue();
  for(const e of quickRun.entries)if(e.status==='succeeded')await qReadEntry(e);
  qMsg('已停止剩余请求，已完成的数据仍可下载。');
 }catch(e){
  $('quickContinue').hidden=false;
  qMsg(qStoppableEntry()?'剩余关键词已停止提交，当前任务状态尚未确认：'+e.message:e.message,true);
 }finally{
  $('quickCancel').disabled=false;
  qControls(false);
 }
}
async function qRunNext(readOnly=false){
  if(quickWorking||!quickRun)return;
  clearTimeout(quickTimer);
  quickWorking=true;
  try{
    const entries=quickRun.entries;
    const entry=entries.find(item=>!['succeeded','failed','cancelled','stopped'].includes(item.status));
    if(quickRun.stopped){await qStop();return}
    if(!entry){
      qControls(false);
      $('quickContinue').hidden=true;
      qStep(quickRecords.length?3:1);
      qMsg(`本批已结束：${entries.filter(item=>item.status==='succeeded').length} 个成功，${entries.filter(item=>item.status==='failed').length} 个失败。`);
      return;
    }
    if(readOnly&&!entry.id){
      qControls(false);
      $('quickContinue').hidden=false;
      qMsg(entry.status==='submitting'?'上次提交尚未确认，继续时会核对原请求。':'本批还有未提交的请求。');
      return;
    }
    qControls(true);
    qStep(2);
    $('quickContinue').hidden=true;
    if(!entry.id){
      entry.status='submitting';
      qSave();
      qQueue();
      const job=await qApi('',entry.params,{'Idempotency-Key':entry.intent});
      entry.id=job.id;
      entry.token=job.token;
      entry.status='queued';
      qSave();
    }
    if(quickRun.stopped){await qStop();return}
    const job=await qApi('/'+entry.id,undefined,{'X-Quick-Token':entry.token});
    entry.status=job.status;
    entry.error=productErrors[job.error_code]||job.error_code||'';
    entry.server={started_at:job.started_at,progress:job.progress,response:job.response};
    qSave();
    if(quickRun.stopped){await qStop();return}
    qQueue();
    qMsg(`正在获取第 ${entries.indexOf(entry)+1} / ${entries.length} 个请求：${qLiveStage(entry)[0]}`);
    if(entry.status==='succeeded')await qReadEntry(entry);
    const done=['succeeded','failed','cancelled'].includes(entry.status);
    quickTimer=setTimeout(()=>qRunNext(readOnly),done?50:4000);
  }catch(err){
    if(quickRun.stopped){await qStop();return}
    qControls(false);
    $('quickContinue').hidden=false;
    qMsg(err.message+' 点击“继续查看进度”恢复；重试会沿用原请求标识。',true);
  }finally{
    quickWorking=false;
  }
}
async function qCatalog(){if(quickCatalog||quickCatalogLoading)return;quickCatalogLoading=true;try{quickCatalog=await qApi('/catalog');$('quickFieldsCatalog').textContent=JSON.stringify(quickCatalog.fields,null,2);$('quickMapsCapability').textContent=quickCatalog.maps?.enabled?'Google Maps：已接通自建商家搜索，可查询电话、网站、评分等并下载 CSV / JSONL；点击左侧 Google Maps。':'Google Maps：暂未开放。'}catch(e){$('quickFieldsCatalog').textContent=e.message;$('quickMapsCapability').textContent='Google Maps：无法检查配置，未在本页开放。'}finally{quickCatalogLoading=false}}
function qValidateLive(searches){if(!qSources().length)throw Error('请选择至少一个数据来源。');if(!searches.length||(! $('quickQuery').value.trim()&&qSources().some(s=>s!=='google_trends'||qTrendsMode()==='keyword')))throw Error('请输入关键词，每行一个。');if(searches.length>20)throw Error(`本批共有 ${searches.length} 个请求，请减少关键词或来源至 20 个以内。`);if(qSources().includes('google_web')&&$('quickWebAfter').value&&$('quickWebBefore').value&&$('quickWebAfter').value>=$('quickWebBefore').value)throw Error('网页开始日期必须早于结束日期。');if(searches.some(x=>x.query.length>300))throw Error('加入网页条件后的单个查询不能超过 300 个字符。');const site=$('quickSite').value.trim();if(qSources().includes('google_web')&&site&&!/^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}$/i.test(site))throw Error('网站请填域名，例如 nature.com，不要带 https:// 或路径。');if(qSources().includes('google_news')){const region=$('quickRegion').value,lang=$('quickLanguage').value,locales=quickCatalog?.news_locales||['US:en','GB:en','SG:en','SG:zh-Hans','HK:zh-Hant','TW:zh-Hant','CN:zh-Hans','IN:en','AU:en','CA:en'];if(!locales.some(x=>x.startsWith(region+':')&&(lang==='zh'?x.includes(':zh'):x.endsWith(':en'))))throw Error('新闻不支持当前地区和语言组合。英语可选美国、英国、新加坡、印度、澳大利亚、加拿大；中文可选新加坡、香港、台湾、中国。')}}
async function qHistory(cursor=null){const p=cursor?{...quickHistoryPayload,cursor}:qHistoryPayload();qControls(true);qStep(2);qMsg('正在读取公开历史数据…');try{const d=await qApi('/history',p);if(!cursor)quickHistoryPayload=p;quickRecords=d.requests.map(r=>({record:r,target:{kind:'public',id:r.request_id,token:d.receipts[r.request_id]}}));quickCursor=d.has_more?d.next_cursor:null;qRender();qStep(3);qMsg(d.has_more?'本页已读取，可下载每个完整请求，或继续查看下一页。':'已读取，没有更多匹配的请求。')}finally{qControls(false)}}
for(const b of document.querySelectorAll('[data-quick-mode]'))b.onclick=()=>{if(quickBusy)return;quickMode=b.dataset.quickMode;document.querySelectorAll('[data-quick-mode]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));document.querySelectorAll('[data-quick-pane]').forEach(x=>x.hidden=x.dataset.quickPane!==quickMode);$('quickOutput').hidden=true;$('quickQueue').hidden=true;$('quickLiveProgress').hidden=true;$('quickContinue').hidden=true;quickRecords=[];qStep(1);qMsg('');qPreview();if(quickMode==='live'){quickRestored=false;qRestoreResults()}};
$('quickForm').addEventListener('input',qPreview);$('quickForm').addEventListener('change',qPreview);
$('quickForm').onsubmit=async ev=>{ev.preventDefault();if(quickBusy)return;try{if(quickMode==='live'){if(quickRun&&!quickRun.stopped&&quickRun.entries.some(e=>!['succeeded','failed','cancelled','stopped'].includes(e.status))){$('quickContinue').hidden=false;$('quickCancel').hidden=false;throw Error('上一批请求尚未结束，请继续查看进度，或先停止剩余请求。')}const searches=qSearches();qValidateLive(searches);quickRestored=true;quickRun={form:Object.fromEntries(['quickQuery','quickRegion','quickLanguage','quickTrendsMode','quickTrendsTime','quickSite','quickPhrase','quickExclude','quickFile','quickWebAfter','quickWebBefore'].map(id=>[id,$(id).value])),sources:qSources(),entries:searches.map(params=>({params,intent:'quick-'+crypto.randomUUID(),status:'pending'})),stopped:false};qSave();quickRecords=[];$('quickOutput').hidden=true;quickCursor=null;qQueue();await qRunNext()}else if(quickMode==='history'){await qHistory()}else{const rid=$('quickRecordId').value.trim();if(!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(rid))throw Error('请输入有效的公开请求 UUID。');qControls(true);qStep(2);qMsg('正在读取请求…');const d=await qApi('/record',{request_id:rid});quickRecords=[{record:d.request,target:{kind:'public',id:d.request.request_id,token:d.token}}];quickCursor=null;qRender();qStep(3);qMsg('完整记录已读取，可选择预览内容或下载。');qControls(false)}}catch(e){qControls(false);qMsg(e.message,true)}};
$('quickResultSection').onchange=qRender;
$('quickMore').onclick=()=>qHistory(quickCursor).catch(e=>qMsg(e.message,true));
$('quickResults').onclick=async ev=>{const b=ev.target.closest('[data-quick-export]');if(!b)return;const t=quickRecords[Number(b.dataset.quickExport)]?.target;if(!t)return;b.disabled=true;try{const path=t.kind==='job'?'/'+t.id+'/export':'/records/'+t.id+'/export',r=await fetch('/api/quick-request'+path+'?format='+b.dataset.format,{headers:{'X-SearchFlow-Quick':'1','X-Quick-Token':t.token}});if(!r.ok){const d=await r.json();throw Error(d.error||'下载失败')}saveBlob(await r.blob(),'searchflow-'+t.id+'.'+b.dataset.format);qStep(4);qMsg('文件已下载，包含该请求完整字段与来源信息。')}catch(e){qMsg(e.message,true)}finally{b.disabled=false}};
$('quickContinue').onclick=async()=>{try{qQueue();if(quickRun?.stopped&&qStoppableEntry()){await qRunNext();return}for(const e of quickRun?.entries||[])if(e.status==='succeeded')await qReadEntry(e);if(quickRun?.stopped&&!qStoppableEntry()){qControls(false);qRender();qMsg('已恢复完成的结果，剩余请求保持停止。')}else await qRunNext()}catch(e){qMsg(e.message,true)}};
$('quickCancel').onclick=async()=>{if(!quickRun)return;quickRun.stopped=true;clearTimeout(quickTimer);for(const e of quickRun.entries)if(e.status==='pending')e.status='stopped';qSave();qQueue();qMsg('正在停止剩余请求…');if(!quickWorking)await qRunNext()};
function qRestoreForm(){if(!quickRun)return;if(quickRun.form){for(const [id,value] of Object.entries(quickRun.form))if($(id))$(id).value=value}else if(quickRun.entries?.length){$('quickQuery').value=[...new Set(quickRun.entries.filter(e=>e.params.source!=='google_trends').map(e=>e.params.query))].join('\n');$('quickRegion').value=quickRun.entries[0].params.region;$('quickLanguage').value=quickRun.entries[0].params.language}const sources=quickRun.sources||quickRun.entries.map(e=>e.params.source);for(const x of document.querySelectorAll('input[name=quickSources]'))x.checked=sources.includes(x.value)}
qRestoreForm();qPreview();
let quickRestored=false;
async function qRestoreResults(){
 if(quickRestored||quickBusy||!quickRun||quickMode!=='live')return;
 quickRestored=true;
 qControls(true);qQueue();qMsg('正在恢复上次查询…');
 try{
  for(const entry of quickRun.entries)if(entry.status==='succeeded')await qReadEntry(entry);
  if(quickRun.stopped){
   qControls(false);$('quickContinue').hidden=!qStoppableEntry();
   qMsg('已恢复上次结果，剩余请求保持停止。');
  }else await qRunNext(true);
 }catch{
  qControls(false);$('quickContinue').hidden=false;
  qMsg('上次结果暂时无法读取，可以继续查看进度。',true);
 }
}
const quickPreviousLoad=loadProductView;
loadProductView=async function(){
 if(view==='api'){await Promise.all([qCatalog(),qRestoreResults()]);return}
 return quickPreviousLoad();
};
'''

def extend(page):
    start=page.index('<section id="apiView"'); end=page.index('</section>',page.index('<details class="panel"><summary>工作台管理权限',start))+len('</section>')
    legacy=page[start:end].replace('<section id="apiView" hidden>','<div hidden inert id="apiLegacyControls">',1);legacy=legacy[:-len('</section>')]+'</div>'
    page=page[:start]+SECTION+legacy+page[end:]
    page=page.replace('配置权限，调用搜索接口与导出结果','选择数据条件，获取并下载完整结果').replace('管理权限与 API 配置','快速获取数据').replace('</style>',CSS+QUICK_LIVE_CSS+'</style>',1)
    marker="window.addEventListener('hashchange',showView);showView();setInterval(refreshView,10000);";assert marker in page
    from .maps_api_ui import extend as maps_api_ui
    from .quick_task_ui import extend as quick_tasks
    return quick_tasks(maps_api_ui(page.replace(marker,JS+'\n'+marker,1)))
