"""Use the existing site session in the embedded Data Analysis workspace."""

API_JS = r'''
async function api(path,payload,options={}){
  const s=session,c=new AbortController();
  controllers.add(c);
  const timer=setTimeout(()=>c.abort(),30000);
  try{
    const r=await fetch('/api/site/insights'+path,{
      method:payload===undefined?'GET':'POST',credentials:'same-origin',signal:c.signal,
      headers:{...(payload===undefined?{}:{'Content-Type':'application/json'}),
               ...(options.intent?{'Idempotency-Key':options.intent}:{})},
      ...(payload===undefined?{}:{body:JSON.stringify(payload)})
    });
    const v=options.binary&&r.ok?await r.blob():await r.json();
    if(s!==session)throw Error('当前分析已切换');
    if(!r.ok){
      if([401,403,404,410].includes(r.status)&&current){
        current=null;$('workspace').hidden=true;$('reviewPanel').hidden=true;$('evidenceList').replaceChildren();
      }
      if(r.status===401)throw Error('站点登录已过期，请重新登录工作台。');
      throw Error(v.error||'请求失败（'+r.status+'）');
    }
    return v;
  }catch(e){
    if(e.name==='AbortError')throw Error('等待超时或读取已停止。写入可能已保存，请刷新核对后重试。');
    throw e;
  }finally{clearTimeout(timer);controllers.delete(c)}
}
'''
ENTER_JS = r'''
async function enter(){
  if(entering)return;
  entering=true;
  try{
    await loadList();
    if(!current&&datasets.length){await selectDataset(datasets[0].id);switchTab('observed')}
  }catch(e){status(e.message,true)}
  finally{entering=false}
}
'''


def extend(page):
    if '/api/site/insights' in page:
        return page
    start = page.index('<details class="panel" id="ti-connectPanel">')
    end = page.index('</details>', start) + len('</details>')
    page = page[:start] + page[end:]
    page = page.replace('<span id="ti-connection" hidden></span>', '', 1)
    start = page.index('<label>数据范围<select id="ti-scope">')
    end = page.index('</label>', start) + len('</label>')
    page = page[:start] + page[end:]
    page = page.replace(
        '<p class="ti-note">直接读取本系统已保存的真实记录，保留采集时间、原始链接和来源；不触发新采集。</p>',
        '<p class="ti-note">读取公开采集历史，或导入评论。同一站点 Key 的登录者可以查看、编辑和导出此处保存的分析。</p>', 1,
    )
    start = page.index('const root=document.getElementById("insightsView");')
    end = page.index('\nreset();', start)+len('\nreset();')
    js = page[start:end]
    js = js.replace("let key=sessionStorage.getItem('searchflowKey')||'',session=0", 'let session=0', 1)
    start_api = js.index('async function api(path,payload,options={})')
    end_api = js.index('function intent(', start_api)
    js = js[:start_api] + API_JS + js[end_api:]
    start_connections = js.index("$('connectForm').onsubmit")
    end_connections = js.index("$('refresh').onclick", start_connections)
    js = js[:start_connections] + js[end_connections:]
    js = js.replace("$('connection').textContent='尚未连接客户空间';$('connectPanel').open=!key;$('connectPanel').hidden=false;", '', 1)
    js = js.replace("$('connection').textContent='客户空间已连接 · '+(model.configured?model.model:'AI 未配置');$('connectPanel').open=false;$('connectPanel').hidden=true;", '', 1)
    js = js.replace("scope:$('scope').value", "scope:'public'", 1)
    js = js.replace("$('scope').value=f.scope||'public';", '', 1)
    js = js.replace("'source','query','scope','from'", "'source','query','from'", 1)
    start_enter = js.index('async function enter(){')
    end_enter = js.index('const originalShowView', start_enter)
    js = js[:start_enter] + ENTER_JS + js[end_enter:]
    if any(needle in js for needle in ('searchflowKey', 'Authorization', "$('connectPanel')", "$('scope')", "$('connection')")):
        raise ValueError('Unexpected customer session code in the shared analysis view')
    return page[:start] + js + page[end:]
