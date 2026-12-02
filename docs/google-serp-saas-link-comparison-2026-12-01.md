# Google 搜索结果 SaaS 如何交付跳转链接

核对日期：2026-12-01。范围为 Google 网页自然搜索结果。对照公开的官方字段、响应示例和更新记录。

## 为什么需要解析

对用户交付的搜索快照，一条记录包括 Google 显示的标题、摘要、名次以及该结果指向的网页。Google 有时直接给出网页地址，有时给 `google.com/goto?…` 这样的中转入口。拿到直链时可直接保存，只有中转入口时需要取得它指向的地址，才能填写目标链接和目标域名。这个步骤在 Google 给出目标地址后即可结束，抓取目标网页正文属于另一项工作。

例如，Google 给的是 `google.com/goto?…`，它指向示例站点的 `example.com/battery-guide`。搜索快照的链接用 `example.com/battery-guide`，原始入口可以单独保存。多个入口若指向同一目标网址，目标网址去重时只算一次，原始搜索排名仍可按出现记录保留。[项目字段约定](google-serp-requirements-2026-10-10.md#3-结构化-json-合同)

## SaaS 官方文档对照

| 平台 | 结构化搜索结果 | 怎么处理跳转 |
| --- | --- | --- |
| SerpApi | 官方 `OpenAI` 示例的 `link` 是 `https://openai.com/`，Google 包装地址在 `redirect_link`。同时有 `position`、`title`、`snippet`。 | 2026-11-02 的更新把自然结果主链接返回 `/goto` 列为缺陷。11-17 工单因再发报告而重开，11-18 至 20 日官方回复称当时前三条已处理、其他位置仍在处理，工单于 11-23 关闭。公开记录没有提供覆盖率。另有 HTML 输出。[自然结果文档](https://serpapi.com/organic-results) · [更新记录](https://www.serpapi.com/blog/serpapi-weekly-changelog-october-26-november-1-2026/) · [官方工单](https://github.com/serpapi/public-roadmap/issues/4315) · [输出格式](https://serpapi.com/search-api#api-results) |
| SearchApi.io | Google Search API 提供 `position`、`title`、`snippet`、`link` 等。 | Google Search API 文档写明前三条自然结果会代为解析。其他需要解析的跳转附 `link_token`，可通过独立的 Google Resolve API 获取目标。独立接口区分已解析、未就绪和终止失败。[Google Search API](https://www.searchapi.io/docs/google) · [Google Resolve API](https://www.searchapi.io/docs/google-resolve-api) |
| DataForSEO | Google Organic Live Advanced 的自然结果示例给出 `url`、`domain`、`title`、排名等；例子中的 `url` 直接指向 T-Mobile 的产品页。 | 另有原始搜索页 HTML 接口。示例能证明交付字段中有目标网址，无法据此判断每一个 `/goto` 的处理范围或失败行为。[结构化接口](https://docs.dataforseo.com/v3/serp/google/organic/live/advanced/) · [原始 HTML](https://docs.dataforseo.com/v3/serp/google/organic/live/html/) |
| Bright Data | 结构化结果 `organic[].link` 示例采用维基百科的 Pizza 条目直链，`display_link` 是搜索页显示文字。 | REST 接口提供原始 HTML 和结构化 JSON。官方集成示例另外处理可能出现的 `/goto`，取得目标后用于引用。[REST API](https://docs.brightdata.com/api-reference/rest-api/serp/serp-api) · [集成示例](https://brightdata.com/blog/ai/nvidia-ai-q-with-bright-data) |
| Oxylabs | 结构化自然结果 `url` 示例含 adidas 站点的具体页面，`url_shown` 记录显示地址。 | Google Search Web API 提供 HTML 和解析后的 JSON。查到的官方接口资料没有给出 `/goto` 全量解析承诺。[响应示例](https://oxylabs.io/products/web-api/scrape/serp) · [接口文档](https://developers.oxylabs.io/api-reference/dedicated-scrapers/search-engine-scrapers#post-v1-scrape-google-search) |

上述内容来自公开文档和示例，未调用商业接口实测。示例证明字段用途，不能用来估算任何平台的解链成功率、覆盖率或耗时。

## 对 SearchFlow 的含义

- 保留项目已有的交付规则。网页自然结果的 `link` 为目标网页地址，原始 Google 入口单独留在 `redirect_link` 或上游记录。有现成直链时直接交付，有中转入口时尝试解析。[项目需求](google-serp-requirements-2026-10-10.md#3-结构化-json-合同) · [适配器](../realtime/free_google.py#L478)
- 搜索返回和链接解析各自记录结果。上游返回 10 条、确认 7 个目标，可以交付这 7 条并提示有 3 条未取得地址。上游有结果但目标全部未解析时，记录为链接解析失败。当前适配器在两种情况下都可能得到 `empty`，即上游无结果和全部未解析。[当前判定](../realtime/free_google.py#L520)
- 2026-11-17 至 18 日的历史样本里，48,589 条上游自然结果中有 48,111 条 `/goto`，约占 99%。这是该历史窗口的构成，说明这批结果要交付目标地址时大量依赖解析。该窗口的 22,181 条为历史去重新增网址，不能用上游条数直接替代。[历史复盘](web-throughput-comparison-2026-12-01.md#4-损失发生在去重之前跳转解析链路)
