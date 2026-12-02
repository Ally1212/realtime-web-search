"""Public SearchFlow entry with the existing quick search and Maps APIs."""
from html import escape
from pathlib import Path

from . import google_research_ui
from .maps_provider import CITIES, availability
from .product import middle_images_enabled
from .ui_icons import JS_ASSETS, source_icon

ASSETS = Path(__file__).with_name('assets')
FILES = {
    '/app.js': ('public-workbench.js', 'text/javascript; charset=utf-8'),
    '/app.css': ('public-workbench.css', 'text/css; charset=utf-8'),
}
REGIONS = {'Singapore': 'SG', 'London': 'GB', 'New York': 'US', 'Tokyo': 'JP',
           'Hong Kong': 'HK', 'Taipei': 'TW', 'Sydney': 'AU', 'Berlin': 'DE'}
PAGE = '''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SearchFlow</title>
<link rel="stylesheet" href="/app.css">
<script src="/app.js" defer></script>
</head>
<body>
<header>
  <a href="/app" class="brand">SearchFlow</a>
  <a href="/app/research" data-text="research">Deep search</a>
  <button id="language" type="button" class="quiet" aria-label="中文, switch to Simplified Chinese"><span lang="zh-CN">中文</span></button>
  <form method="post" action="/api/account/logout" id="logout" hidden><button class="quiet" data-text="logout">Sign out</button></form>
</header>
<main>
  <h1 data-text="heading">Search and export data</h1>
  <p data-text="intro">Run a search, view your results, and download them as CSV or JSONL.</p>
  <p role="status" id="notice"></p>
  <section id="welcome">
    <a class="action google" href="/api/account/google/start">GOOGLE_MARK<span data-text="signin">Sign in with Google</span></a>
    <p data-text="limits">Free access includes 5 new requests per UTC day and 30 successful searches per UTC month.</p>
  </section>
  <section id="workspace" hidden>
    <p id="usage" role="status"></p>
    <form id="search">
      <div class="fields">
        <label><span data-text="source">Source</span>
          <select id="source">
            <option value="google_web" translate="no">Google Search</option>
            MAPS_OPTION
            <option value="google_news" translate="no">Google News</option>
            IMAGES_OPTION
            <option value="google_trends" translate="no">Google Trends</option>
          </select>
        </label>
        <label><span data-text="language">Result language</span>
          <select id="resultLanguage">
            <option value="en" data-text="english">English</option>
            <option value="zh" data-text="chinese">Simplified Chinese</option>
          </select>
        </label>
      </div>
      <div class="fields" id="mapFields" hidden>
        <label><span data-text="mode">Search type</span>
          <select id="mapMode">
            <option value="text" data-text="keyword">Keyword</option>
            <option value="nearby" data-text="nearby">Nearby businesses</option>
          </select>
        </label>
        <label><span data-text="city">City</span><select id="city">CITIES</select></label>
        <label><span data-text="radius">Radius</span>
          <select id="radius"><option value="1000">1 km</option><option value="5000" selected>5 km</option><option value="10000">10 km</option></select>
        </label>
      </div>
      <label><span id="queryLabel">Keywords</span><input id="query" name="q" maxlength="300" required></label>
      <button id="submit" class="action" data-text="search">Search</button>
      <button id="cancel" type="button" class="quiet" data-text="cancel" hidden>Cancel search</button>
      <button id="retry" type="button" class="quiet" data-text="retry" hidden>Check progress</button>
      <p id="searchScope" hidden></p>
    </form>
    <section id="output" aria-labelledby="resultTitle" hidden>
      <div class="result-header">
        <h2 id="resultTitle" data-text="results">Results</h2>
        <div id="downloads" hidden>
          <a id="csv" data-text="csv">Download CSV</a>
          <a id="jsonl" data-text="jsonl">Download JSONL</a>
        </div>
      </div>
      <p id="resultContext" hidden></p>
      <ul id="rows"></ul>
      <details id="raw" hidden><summary data-text="json">View JSON</summary><pre id="payload"></pre></details>
    </section>
  </section>
</main>
<footer><a href="PRIVACY" data-text="privacy">Privacy</a><a href="TERMS" data-text="terms">Terms</a></footer>
</body>
</html>'''


def page(config, *, research=False):
    footer = (PAGE[PAGE.index('<footer>'):]
              .replace('href="PRIVACY"', f'href="{escape(config.privacy_url)}"')
              .replace('href="TERMS"', f'href="{escape(config.terms_url)}"'))
    if research:
        head = PAGE[:PAGE.index('<header>')].replace('lang="en"', 'lang="zh-CN"')
        head = head.replace('<script src="/app.js" defer></script>',
                            '<link rel="stylesheet" href="/app/research.css">'
                            '<script src="/app/research.js" defer></script>')
        return (head + '<header><a href="/app" class="brand">SearchFlow</a><a href="/app">返回搜索</a></header>'
                '<main><h1>搜索研究</h1><p id="notice" role="status"></p>'
                + google_research_ui.section().replace('data-session="loading" hidden', 'data-session="loading"', 1)
                + '</main>' + footer.replace('>Privacy<', '>隐私政策<').replace('>Terms<', '>使用条款<'))
    cities = ''.join(f'<option value="{escape(city)}" data-region="{REGIONS.get(city, "US")}">{escape(city)}</option>'
                     for city in CITIES)
    return (PAGE[:PAGE.index('<footer>')].replace('>CITIES<', '>' + cities + '<')
            .replace('GOOGLE_MARK', source_icon('google_web', 18))
            .replace('MAPS_OPTION', '<option value="google_maps" translate="no">Google Maps</option>'
                     if availability()['enabled'] else '')
            .replace('IMAGES_OPTION', '<option value="google_images" translate="no">Google Images</option>'
                     if middle_images_enabled() else '') + footer)


RESEARCH_STYLES = """
:root{--line:#ddd;--muted:#525252;--blue:#174ea6;--green:#228049}
header,main,footer{width:min(100% - 32px,1100px)}
.panel{background:#fff;border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:14px}
.muted,.help{color:var(--muted);font-size:13px}
fieldset{min-width:0} input,select{min-width:0}
button{cursor:pointer;border:1px solid var(--line);background:#fff;color:#171717;padding:6px 12px}
button:disabled{cursor:default;opacity:.5}
.mi{width:16px;height:16px;vertical-align:middle;fill:currentColor}
.kv-table,.gr-table{overflow-x:auto}table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:8px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
@media(max-width:480px){.gr-history-controls label,.gr-history-controls input{min-width:0;width:100%}}
"""

RESEARCH_HELPERS = r"""
const $=id=>document.getElementById(id);
const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const time=value=>value?new Date(value).toLocaleString('zh-CN'):'未知';
const fmt=value=>value==null?'未知':Number(value).toLocaleString('zh-CN');
const safeLink=value=>{try{const url=new URL(value);return ['https:','http:'].includes(url.protocol)?esc(url.href):'#'}catch{return '#'}};
function notice(message,error=false){$('notice').textContent=message;$('notice').dataset.error=String(error);}
function productTable(headers,rows){
  return '<div class="gr-table"><table><thead><tr>'+headers.map(h=>'<th scope="col">'+esc(h)+'</th>').join('')
    +'</tr></thead><tbody>'+rows.join('')+'</tbody></table></div>';
}
function saveBlob(blob,filename){
  const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=filename;a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
"""


def asset(path):
    if path == '/app/research.css':
        return (google_research_ui.CSS + RESEARCH_STYLES).encode(), 'text/css; charset=utf-8'
    if path == '/app/research.js':
        code = JS_ASSETS + RESEARCH_HELPERS + google_research_ui.JS + '\nloadGoogleResearch();'
        return code.encode(), 'text/javascript; charset=utf-8'
    filename, mime = FILES[path]
    return (ASSETS / filename).read_bytes(), mime
