(() => {
'use strict';
const byId = id => document.getElementById('gam-' + id);
const html = value => String(value ?? '').replace(/[&<>"']/g, char =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[char]));
const utcDate = value => value ? value.slice(0, 10) : '未知';
const utcTime = value => value ? value.slice(0, 16).replace('T', ' ') : '时间未知';
const percent = (part, whole) => whole ? new Intl.NumberFormat('zh-CN', {style:'percent', maximumFractionDigits:1}).format(part / whole) : '—';
const visibleQuery = query => query;
function link(url, label) {
  try {
    const parsed = new URL(url);
    if (['https:', 'http:'].includes(parsed.protocol) && !parsed.username && !parsed.password) {
      return `<a href="${html(parsed.href)}" target="_blank" rel="noopener noreferrer">${html(label || url)}</a>`;
    }
  } catch { /* Missing or invalid URLs remain plain text. */ }
  return html(label || url || '链接未知');
}

function option(select, value, label) {
  select.add(new Option(label, value));
}

function summary(primary, context) {
  return `<div class="statline"><strong>${html(primary)}</strong><span>${html(context)}</span></div>`;
}

function detail(title, content) {
  return `<details class="evidence"><summary>${html(title)}</summary>${content}</details>`;
}

function table(label, heads, rows) {
  return `<div class="table-wrap" tabindex="0" role="region" aria-label="${html(label)}"><table>
    <thead><tr>${heads.map(head => `<th scope="col">${html(head)}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(([heading, ...cells]) => `<tr><th scope="row">${heading}</th>${cells.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody>
    </table></div>`;
}

function evidenceList(rows, render) {
  return `<ul class="evidence-list">${rows.map(row => `<li>${render(row)}</li>`).join('')}</ul>`;
}

const search = new Map();
let newsRows = [];
const first = byId('query-a');
const second = byId('query-b');
const websiteSelect = byId('host');
const websites = new Map();
let websiteQueryCount = 0;

function loadWeb(tab, rows) {
  if (tab === 'compare') {
    search.clear();
    first.replaceChildren();
    second.replaceChildren();
    for (const row of rows) {
      search.set(row.query, row);
      option(first, row.query, row.query);
      option(second, row.query, row.query);
    }
    const examples = rows.filter(row => /battery technology (infrastructure|projects) Thailand after:/.test(row.query));
    if (examples.length === 2) {
      first.value = examples[0].query;
      second.value = examples[1].query;
    } else if (rows.length > 1) {
      second.selectedIndex = 1;
    }
    renderComparison();
    return;
  }
  websites.clear();
  websiteSelect.replaceChildren();
  websiteQueryCount = rows.length;
  for (const row of rows) {
    for (const item of row.items) {
      if (!item.host || !item.url) continue;
      if (!websites.has(item.host)) websites.set(item.host, []);
      websites.get(item.host).push({row, item});
    }
  }
  for (const host of [...websites.keys()].sort()) option(websiteSelect, host, host);
  if (websites.has('batterystewardship.org.nz')) websiteSelect.value = 'batterystewardship.org.nz';
  renderWebsite();
}

function webLinks(row) {
  return new Map(row.items.filter(item => item.url).map(item => [item.url, item]));
}

function renderComparison() {
  const aRow = search.get(first.value);
  const bRow = search.get(second.value);
  const output = byId('comparison');
  if (search.size < 2) {
    output.innerHTML = '<p class="empty">需要至少两个有结果的首页查询。可扩大时间或更换关键词。</p>';
    return;
  }
  if (aRow === bRow) {
    output.innerHTML = '<p class="empty" role="status">请选择两个不同的查询。</p>';
    return;
  }
  if (['region', 'language', 'provider', 'device'].some(key => aRow[key] !== bRow[key])) {
    output.innerHTML = '<p class="empty">所选查询的采集条件不同，请选择相同地区、语言、提供方和设备字段的查询。</p>';
    return;
  }
  const a = webLinks(aRow);
  const b = webLinks(bRow);
  const shared = [...a.keys()].filter(url => b.has(url));
  const onlyA = [...a.keys()].filter(url => !b.has(url));
  const onlyB = [...b.keys()].filter(url => !a.has(url));
  const total = shared.length + onlyA.length + onlyB.length;
  const show = (urls, source) => urls.length ? evidenceList(urls, url => link(url, source.get(url).title)) : '<p class="fine">这组没有链接。</p>';
  output.innerHTML = summary(`共有 ${shared.length} / ${total} 个链接`, `重合率 ${percent(shared.length, total)} · A 有 ${a.size} 个，B 有 ${b.size} 个`)
    + detail(`共有链接（${shared.length}）`, show(shared, a))
    + detail(`仅查询 A 有（${onlyA.length}）`, show(onlyA, a))
    + detail(`仅查询 B 有（${onlyB.length}）`, show(onlyB, b))
    + detail('查看采样记录', evidenceList([aRow, bRow], row =>
      `${html(row.query)}<br><span class="fine">${utcTime(row.completed_at)} UTC · 请求 <code>${html(row.request_id)}</code></span>`));
}

function renderWebsite() {
  const visits = websites.get(websiteSelect.value);
  if (!visits) {
    byId('website').innerHTML = '<p class="empty">这批样本没有可归属到域名的链接。</p>';
    return;
  }
  const pages = new Map();
  for (const visit of visits) {
    if (!pages.has(visit.item.url)) pages.set(visit.item.url, []);
    pages.get(visit.item.url).push(visit);
  }
  const queries = new Set(visits.map(visit => visit.row.query));
  const rows = [...pages.values()].sort((a, b) => b.length - a.length).map(matches => {
    const {item} = matches[0];
    return [
      link(item.url, item.title),
      String(new Set(matches.map(visit => visit.row.query)).size),
      `<details><summary>${html(visibleQuery(matches[0].row.query))}${matches.length > 1 ? ` 等 ${matches.length} 条记录` : ''}</summary>${evidenceList(matches, ({row, item}) =>
        `${html(row.query)}<br><span class="fine">${utcTime(row.completed_at)} UTC · 观测名次 ${html(item.rank ?? '未知')} · <code>${html(row.request_id)}</code></span>`)}</details>`,
    ];
  });
  byId('website').innerHTML = summary(`命中 ${queries.size} / ${websiteQueryCount} 个样本查询`, `${pages.size} 个去重页面 · ${visits.length} 次结果出现`)
    + table('网站页面和命中查询', ['Google 展示页面', '命中查询', '查询与原始记录'], rows);
}

function renderNews() {
  if (!newsRows.length) {
    byId('news').innerHTML = '<p class="empty">所选范围内没有标题或摘要可供分析。可扩大时间或换用保存过的完整查询词。</p>';
    return;
  }
  const groups = new Map();
  let records = 0;
  let noText = 0;
  for (const row of newsRows) {
    for (const item of row.items) {
      records++;
      const title = item.title || '';
      const snippet = item.snippet || '';
      const text = title + (snippet && snippet !== title ? '\n' + snippet : '');
      if (!text.trim()) { noText++; continue; }
      if (!groups.has(text)) groups.set(text, []);
      groups.get(text).push({row, item});
    }
  }
  const publisherGroups = new Map();
  for (const group of groups.values()) {
    const labels = [...new Set(group.map(({item}) => item.publisher?.trim()).filter(Boolean))];
    const publisher = labels.length === 1 ? labels[0] : labels.length ? '发布者标记不一致' : '发布者未知';
    if (!publisherGroups.has(publisher)) publisherGroups.set(publisher, []);
    publisherGroups.get(publisher).push(group);
  }
  const rows = [...publisherGroups.entries()].sort((a,b) => b[1].length - a[1].length || a[0].localeCompare(b[0])).map(([publisher, matches]) => [
    html(publisher),
    String(matches.length),
    `<details><summary>查看报道</summary>${evidenceList(matches, group => {
      const preferred = group.find(({item}) => item.host && item.host !== 'news.google.com') || group[0];
      const {item} = preferred;
      return `${link(item.url, item.title)}<br><span class="fine">${utcDate(item.published_at)} · ${group.length} 条原记录</span>
        <details><summary>原始记录</summary>${evidenceList(group, ({row, item}) =>
          `${link(item.url, '打开保存的链接')} · ${utcTime(row.completed_at)} UTC · 请求 <code>${html(row.request_id)}</code> · 序号 ${html(item.ordinal)}`)}</details>`;
    })}</details>`,
  ]);
  byId('news').innerHTML = summary(`${records} 条新闻记录 · ${groups.size} 组文本`, `${newsRows[0].query} · ${newsRows.length} 次保存请求`)
    + (noText ? caption(`${noText} 条记录的标题和摘要缺失，未纳入文本组。`) : '')
    + (rows.length ? table('已存新闻发布者', ['发布者', '文本组数', '报道证据'], rows.slice(0, 6)) : '')
    + (rows.length > 6 ? detail(`查看其余发布者（${rows.length - 6}）`, table('其余已存新闻发布者', ['发布者', '文本组数', '报道证据'], rows.slice(6))) : '')
    + detail('查看去重口径', '<p class="fine">保存的完整标题加摘要完全相同时归到同一组。每组计入一个发布者。保留每次出现和保存链接。发布者取自当时保存的来源标记。</p>');
}

const research = {
  trends: [...analysisModuleExamples.trends],
  maps: [...analysisModuleExamples.maps],
  images: [],
  coverage: null,
};
const formatIndex = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 1, minimumFractionDigits: 1});
const formatCount = new Intl.NumberFormat('zh-CN');
const asNumber = value => Number.isFinite(value) ? formatCount.format(value) : '未知';
const caption = text => `<p class="fine">${html(text)}</p>`;
const researchEvidence = (id, time) => `<span class="fine">${utcTime(time)} UTC · <code>${html(id)}</code></span>`;

function renderInterest() {
  const series = research.trends[Number(byId('interest-sample').value)];
  const n = Number(byId('interest-days').value);
  const points = series.points.filter(point => !point.is_partial).slice(-n * 2);
  const output = byId('interest-result');
  const full = points.length === n * 2 && points.every((point, i) =>
    point.has_data !== false && Number.isFinite(point.value) && point.value >= 0 && point.value <= 100 && (!i || Date.parse(point.timestamp) - Date.parse(points[i - 1].timestamp) === 86400000));
  if (!full) {
    output.innerHTML = '<p class="empty" role="status">这个时段缺少连续、完整的日数据，请选更短的时段。</p>';
    return;
  }
  const earlier = points.slice(0, n);
  const recent = points.slice(n);
  const mean = rows => rows.reduce((sum, row) => sum + row.value, 0) / rows.length;
  const before = mean(earlier);
  const after = mean(recent);
  const high = Math.max(...recent.map(point => point.value));
  const peaks = recent.filter(point => point.value === high).map(point => utcDate(point.timestamp));
  const bar = (name, rows, value) => `<li><span>${name} <small>${utcDate(rows[0].timestamp)} 至 ${utcDate(rows.at(-1).timestamp)}</small></span>
    <span class="index-track" aria-hidden="true"><span style="width:${value}%"></span></span><strong>${formatIndex.format(value)}</strong></li>`;
  output.innerHTML = summary(`日均指数从 ${formatIndex.format(before)} 到 ${formatIndex.format(after)}`, `${series.query} · ${series.region} · 相邻各 ${n} 天`)
    + `<ul class="index-bars" aria-label="两段平均相对热度">${bar('较早时段', earlier, before)}${bar('最近时段', recent, after)}</ul>`
    + caption(`最近时段最高为 ${high}，出现在 ${peaks.join('、')}。相对指数按同一份 0–100 曲线比较，采样于 ${utcTime(series.observed_at)} UTC。`)
    + detail('查看逐日指数', table('逐日相对热度指数', ['日期（UTC）', '相对指数'], points.map(point => [
      utcDate(point.timestamp), asNumber(point.value),
    ])));
}

const marketChoice = byId('market-sample');
const categories = byId('market-category');
research.maps.forEach((sample, i) => option(marketChoice, String(i), sample.label));

function selectMarket() {
  const sample = research.maps[Number(marketChoice.value)];
  categories.replaceChildren();
  option(categories, '', '全部类别');
  const named = new Set(sample.places.map(place => place.category).filter(Boolean));
  for (const category of [...named].sort()) option(categories, category, category);
  renderMarket();
}

function renderMarket() {
  const sample = research.maps[Number(marketChoice.value)];
  const filter = byId('market-filter').value;
  const sort = byId('market-sort').value;
  const selected = sample.places.filter(place => {
    if (categories.value && place.category !== categories.value) return false;
    if (filter === 'reviewed') return place.rating !== null && place.reviews !== null && place.rating >= 4.5 && place.reviews >= 100;
    if (filter === 'website') return Boolean(place.website);
    return true;
  }).sort((a, b) => sort === 'reviews' ? (b.reviews ?? -1) - (a.reviews ?? -1) : (a.distance ?? Infinity) - (b.distance ?? Infinity));
  const rows = selected.map(place => [
    place.mapsUrl ? link(place.mapsUrl, place.name) : html(place.name),
    html(place.category || '未知'),
    place.rating === null ? '未知' : formatIndex.format(place.rating),
    asNumber(place.reviews),
    place.distance === null ? '未知' : `${asNumber(Math.round(place.distance))} 米`,
    `<details><summary>查看详情</summary>${caption(place.address || '地址未知')}
       <p class="fine">${place.website ? link(place.website, '保存的网站') : '未保存网站'}${place.id ? ` · <code>${html(place.id)}</code>` : ''}</p></details>`,
  ]);
  byId('market-result').innerHTML = summary(`保留 ${rows.length} / ${sample.places.length} 家`, `${sample.label} · 搜索半径 ${asNumber(sample.scope.radius_m)} 米`)
    + (rows.length ? table('筛选后的本地商家', ['商家', '类别', '评分', '评价数', '距离', '证据'], rows)
      : '<p class="empty" role="status">没有符合这组条件的商家。可以放宽类别或筛选标准。</p>')
    + detail('查看搜索条件', `${caption(`查询 ${sample.scope.query} · ${sample.scope.region} / ${sample.scope.language} · 距离按该次搜索中心计；评分、评价数和商家资料为当时快照。`)}
       <p class="fine">${sample.id ? researchEvidence(sample.id, sample.timestamp) : html(utcTime(sample.timestamp)) + ' UTC · 历史示例'}</p>`);
}

const imageChoice = byId('image-sample');
function loadImages(rows) {
  research.images = rows;
  imageChoice.replaceChildren();
  for (const [index, sample] of rows.entries()) {
    option(imageChoice, String(index), sample.query + ' · ' + utcTime(sample.completedAt) + ' UTC');
  }
  imageChoice.disabled = !rows.length;
  renderImages();
}

function renderImages() {
  const sample = research.images[Number(imageChoice.value)];
  if (!sample) {
    byId('image-result').innerHTML = '<p class="empty">这组筛选没有已存图片记录。可扩大时间或换一个查询。</p>';
    return;
  }
  const minWidth = Number(byId('image-width').value);
  const selected = sample.items.filter(item => !minWidth || (Number.isFinite(item.width) && item.width >= minWidth));
  const pages = new Map();
  for (const item of selected) {
    if (!item.sourceUrl) continue;
    if (!pages.has(item.sourceUrl)) pages.set(item.sourceUrl, []);
    pages.get(item.sourceUrl).push(item);
  }
  const unknown = selected.filter(item => !item.sourceUrl);
  const rows = [...pages.entries()].sort((a, b) => b[1].length - a[1].length).map(([url, items]) => [
    link(url, items[0].title || url),
    String(items.length),
    `<details><summary>查看候选图片</summary>${evidenceList(items, imageReference)}</details>`,
  ]);
  byId('image-result').innerHTML = summary(`保留 ${selected.length} / ${sample.items.length} 条图片记录`, `${pages.size} 个去重来源页${unknown.length ? ` · ${unknown.length} 条缺少出处` : ''}`)
    + (rows.length ? table('按来源页归组的图片', ['来源页', '候选数', '图片链接与尺寸'], rows) : '')
    + (unknown.length ? detail('查看出处未知的记录', evidenceList(unknown, imageReference)) : '')
    + (selected.length ? '' : '<p class="empty" role="status">这个样本没有符合尺寸要求的图片记录。试试更低的宽度门槛。</p>')
    + detail('查看采样口径', `${caption('同一个已存来源页网址只计一次。尺寸为采集时记录，图片使用许可需要回来源页核对。')}
       <p class="fine">${researchEvidence(sample.requestId, sample.completedAt)}</p>`);
}

function imageReference(item) {
  return `${link(item.imageUrl, item.title || '打开保存的图片链接')} · ${item.width && item.height ? `${asNumber(item.width)} × ${asNumber(item.height)} 像素` : '尺寸未知'}`;
}

const statusLabel = {empty:'空结果',captcha:'验证码拦截',blocked:'请求受阻',http_error:'HTTP 错误',service_error:'服务错误'};
function renderCoverage() {
  const sample = research.coverage;
  const mode = byId('coverage-filter').value;
  const selected = sample.rows.filter(row => mode === 'all' || (mode === 'previous' ? row.previous_hits > 0 : row.previous_hits === 0));
  const rows = selected.map(row => [
    `${html(row.query)}<p class="fine">${html([row.region,row.language,row.provider,row.device || '设备未知'].filter(Boolean).join(' · '))}</p>`,
    html(statusLabel[row.classification] || row.classification),
    row.lastHit
      ? `<details><summary>${row.previous_hits} 次有结果</summary><p>${researchEvidence(row.lastHit.requestId, row.lastHit.completedAt)}</p></details>`
      : '未见有结果',
    `<details><summary>${utcDate(row.completed_at)}</summary><p>${researchEvidence(row.request_id, row.completed_at)}</p></details>`,
  ]);
  byId('coverage-result').innerHTML = summary(`显示 ${selected.length} 个缺口`, `共 ${sample.requests} 个查询条件组 · ${sample.gaps} 组最新记录缺少结果`)
    + (rows.length ? table('电池相关查询缺口', ['查询', '最新状态', '已存历史', '最近一次请求（UTC）'], rows)
      : caption(sample.requests ? '当前筛选下没有查询缺口。' : '此范围没有已保存的 Web 首页查询。'))
    + (sample.gaps > sample.rows.length ? caption(`最多展示 ${sample.rows.length} 组缺口，优先显示过去有结果的查询。可缩小筛选。`) : '')
    + detail('查看缺口口径', caption(`公开 Web 首页，按查询词、地区、语言、提供方和已存设备字段分组。每组取筛选时段内最新一条，历史判断也限于此时段。读取时间 ${utcTime(sample.read_at)} UTC。`));
}

const interestChoice = byId('interest-sample');

function syncTrends(extra = []) {
  const existing = new Set(research.trends.map(row => [row.query,row.region,row.observed_at].join('|')));
  const loaded = typeof quickRecords === 'undefined' ? [] : quickRecords.map(entry => entry.record);
  for (const record of [...loaded, ...extra]) {
    if (record.source !== 'google_trends') continue;
    for (const topic of record.topics || []) {
      const series = topic.numeric_trend_series;
      if (!Array.isArray(series?.points)) continue;
      const key = [series.query,series.region,series.observed_at].join('|');
      if (existing.has(key)) continue;
      existing.add(key);
      research.trends.push({...series,label:`${series.query} · ${series.region} · ${utcTime(series.observed_at)} UTC`});
    }
  }
  const selection = interestChoice.value;
  interestChoice.replaceChildren();
  research.trends.forEach((series, i) => option(interestChoice, String(i), series.label));
  if (selection) interestChoice.value = selection;
  else if (research.trends.length > 1) interestChoice.selectedIndex = research.trends.length - 1;
  renderInterest();
}

async function readTrendReceipt() {
  const entry = typeof quickRun === 'undefined' ? null : [...(quickRun?.entries || [])]
    .reverse().find(row => row.id && row.token && row.status === 'succeeded' && row.params?.source === 'google_trends');
  const status = byId('trends-status');
  if (!entry) {
    status.textContent = '此浏览器没有可读取的已完成 Trends 任务。';
    return;
  }
  const button = byId('use-trends');
  button.disabled = true;
  status.textContent = '正在读取已有结果…';
  try {
    const response = await fetch('/api/quick-request/' + encodeURIComponent(entry.id) + '/data', {
      headers: {'X-SearchFlow-Quick':'1', 'X-Quick-Token':entry.token},
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) throw new Error('热度结果暂时不可读。请检查任务或登录状态。');
    const record = await response.json();
    const series = record.topics?.find(topic => Array.isArray(topic.numeric_trend_series?.points))?.numeric_trend_series;
    if (!series) throw new Error('此任务只包含地区热榜，关键词时段对比需要一份数字热度曲线。');
    syncTrends([record]);
    const index = research.trends.findIndex(row => row.query === series.query && row.region === series.region
      && row.observed_at === series.observed_at);
    if (index >= 0) interestChoice.value = String(index);
    renderInterest();
    status.textContent = '已读取已存热度结果。';
  } catch (error) {
    status.textContent = error.name === 'TimeoutError' ? '读取超时，请重试。' : error.message;
  } finally {
    button.disabled = false;
  }
}

async function readMapReceipt() {
  const button = byId('use-maps');
  const status = byId('maps-status');
  button.disabled = true;
  status.textContent = '正在读取已有结果…';
  try {
    let entry;
    try { entry = JSON.parse(localStorage.getItem('sf-maps-last') || 'null'); } catch {}
    if (!entry?.id || !entry?.token) {
      status.textContent = '此浏览器没有可读取的地图任务。仍可使用历史示例。';
      return;
    }
    const response = await fetch('/api/maps/jobs/' + encodeURIComponent(entry.id) + '/results', {
      headers: {'X-SearchFlow-Quick':'1', 'X-Quick-Token':entry.token},
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) {
      status.textContent = response.status === 410 ? '地图快照已过期。'
        : response.status === 401 ? '登录已过期，请重新登录。' : '暂时无法读取地图结果。';
      return;
    }
    const job = await response.json();
    const names = job.parameters || {};
    const snapshot = job.result_cache;
    if (!Array.isArray(snapshot?.places)) throw new Error('missing map snapshot');
    const label = (names.query || names.included_type || '地图搜索') + ' · 本浏览器';
    const map = {label, id:job.id, scope:{...names, radius_m:snapshot.search_area?.radius_m ?? names.radius_m},
      timestamp:job.completed_at,
      places:snapshot.places.map(place => ({
        name:place.name, id:place.place_id || place.data_id, address:place.formatted_address,
        category:place.primary_type, rating:place.rating ?? null,
        reviews:place.user_rating_count ?? null, distance:place.distance_m ?? null,
        website:place.website_uri, mapsUrl:place.google_maps_uri,
      }))};
    let index = research.maps.findIndex(saved => saved.id === job.id);
    if (index === -1) {
      index = research.maps.length;
      research.maps.push(map);
      option(marketChoice, String(index), label);
    } else research.maps[index] = map;
    marketChoice.value = String(index);
    selectMarket();
    status.textContent = '已读取已存地图结果。';
  } catch {
    status.textContent = '暂时无法读取地图结果，请稍后重试。';
  } finally {
    button.disabled = false;
  }
}

const root = document.getElementById('analysisModules');
const tabs = [...root.querySelectorAll('[data-gam-tab]')];
const activeReads = new WeakMap();
const completedForms = new WeakSet();

async function readModule(form) {
  const panel = form.closest('section');
  const output = panel.querySelector('.gam-results');
  const feedback = panel.querySelector('.gam-status');
  const button = form.querySelector('button[type=submit]');
  const tab = panel.id.slice(4);
  const query = new URLSearchParams(new FormData(form));
  query.set('kind', form.dataset.kind);
  activeReads.get(form)?.abort();
  const controller = new AbortController();
  activeReads.set(form, controller);
  const timeout = setTimeout(() => controller.abort(), 18000);
  button.disabled = true;
  feedback.textContent = '正在读取已保存的历史…';
  output.hidden = true;
  try {
    const read = typeof googleResearchRead === 'function' ? googleResearchRead : fetch;
    const response = await read('/api/site/research/analysis-modules?' + query, {signal:controller.signal});
    if (response.status === 401) throw new Error('登录已过期，请重新登录。');
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.error || '暂时无法读取历史，请重试。');
    }
    const {data} = await response.json();
    if (activeReads.get(form) !== controller) return;
    if (form.dataset.kind === 'web') loadWeb(tab, data.rows);
    if (tab === 'publishers') { newsRows = data.rows; renderNews(); }
    if (tab === 'image-sources') loadImages(data.rows);
    if (tab === 'coverage') { research.coverage = data; renderCoverage(); }
    const scope = [data.country?.toUpperCase() || '全部地区', data.language || '全部语言'];
    const wording = form.dataset.kind === 'web'
      ? `${data.rows.length} 个查询，每个查询取最新成功首页`
      : tab === 'coverage' ? `${data.requests} 个查询条件组` : `${data.rows.length} 次已存请求`;
    feedback.textContent = `${wording} · ${query.get('days')} 天 · ${scope.join(' / ')}${data.truncated ? ' · 显示最近样本，可缩小范围重查' : ''}`;
    output.hidden = false;
    completedForms.add(form);
  } catch (error) {
    if (activeReads.get(form) !== controller) return;
    feedback.textContent = error.name === 'AbortError' ? '读取超时，请重试。' : error.message;
    completedForms.delete(form);
  } finally {
    clearTimeout(timeout);
    if (activeReads.get(form) === controller) {
      activeReads.delete(form);
      button.disabled = false;
    }
  }
}

function showPanel(name) {
  for (const tab of tabs) {
    const active = tab.dataset.gamTab === name;
    tab.setAttribute('aria-pressed', String(active));
    byId(tab.dataset.gamTab).hidden = !active;
  }
  if (name === 'interest') syncTrends();
  const form = byId(name).querySelector('form');
  if (form && !completedForms.has(form) && !activeReads.has(form)) readModule(form);
}

for (const form of root.querySelectorAll('form')) {
  form.addEventListener('submit', event => {
    event.preventDefault();
    readModule(form);
  });
}
for (const tab of tabs) tab.addEventListener('click', () => showPanel(tab.dataset.gamTab));
root.addEventListener('toggle', () => {
  if (root.open && tabs.every(tab => tab.getAttribute('aria-pressed') === 'false')) showPanel('compare');
});
first.addEventListener('change', renderComparison);
second.addEventListener('change', renderComparison);
websiteSelect.addEventListener('change', renderWebsite);
byId('interest-days').addEventListener('change', renderInterest);
interestChoice.addEventListener('change', renderInterest);
byId('use-trends').addEventListener('click', readTrendReceipt);
marketChoice.addEventListener('change', selectMarket);
byId('use-maps').addEventListener('click', readMapReceipt);
for (const id of ['market-category', 'market-filter', 'market-sort']) byId(id).addEventListener('change', renderMarket);
for (const id of ['image-sample', 'image-width']) byId(id).addEventListener('change', renderImages);
byId('coverage-filter').addEventListener('change', renderCoverage);
selectMarket();
})();
