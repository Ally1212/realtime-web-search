# Google Trends 接入与验收说明

更新：2026-12-10（新加坡时间）。审计编号：`maps-trends-acceptance-20261209`。

本轮 Google Trends 中台接入与已列功能验收：**通过**。GT-01 至 GT-06 均已完成中台建单、采集或历史读取、回执、固定版本、观察、客户读取及导出核验；周期非空两轮、原版本、观察与导出证据已补齐。

本文“通过”的范围是当前已接入中台的产品能力。地区分布、相关主题/查询、多关键词比较等高级 Trends 图表属于后续扩展，不在本轮验收功能清单内，不表示当前采集器已经支持。

## 1. 接入与交付约定

```text
Base URL: https://www.marsyoo.com
Authorization: Bearer <Trends 应用 API Key>
Content-Type: application/json
source_platform: google_trends
dataset_id: social_media_raw（本次生产路由）
```

应用须有 Trends 对应数据集的查询、订阅、固定版本、正文/载荷、快照读取及导出权限与额度。文档 Token、Collector Key 不替代应用 Key。不同应用应先确认自己的数据集路由，不把 social_media_raw 任意改成 google_maps_raw 或伪造其他来源。

| 编号 | 功能及用途 | 入口 | 契约 / 实现 / 生产 / 真实交付 | 完整验收 |
| --- | --- | --- | --- | --- |
| GT-01 | 检索已存 Trends 数据 | POST `/v1/search/history` | 支持 / 已实现 / 已启用 / 已读取 | 通过：本轮分页、重查和空查询 |
| GT-02 | 实时地区当前热点 | POST `/v1/live-queries`，regional_hotlist | 支持 / RSS 关联链接 / 已启用 / 3 条 | 通过：本轮 US 样本，不代表所有地区 |
| GT-03 | 实时单关键词历史热度 | 同上，keyword | 支持 / Explore 时间序列 / 已启用 / 五种固定范围，5 序列共 607 点 | 通过：本轮指定窗口，不代表全部地区或粒度 |
| GT-04 | 一次性热点关键词匹配 | POST `/v1/collection/subscriptions`，once | 支持 / RSS 与官方 HTML 快照 / 已启用 / 1 条与正常无匹配 | 通过：仅当前可见部分观测 |
| GT-05 | 周期热点关键词匹配 | 同上，recurring | 支持 / 已实现 / 已启用 / 同订阅两轮各 1 条及空周期 | 通过：本轮窗口、控制、身份、原版与观察 |
| GT-06 | 指定版本、观察与工具导出 | versions、snapshots、项目工具 | 支持 / 已实现 / 已启用 / 已逐字段导出核对 | 通过：已列样本 |

`max_items` 是最大交付数，不保证足额。曲线按时间序列计 1 个实体，不按点数冒充几十条交付。实时热点的交付单位是主题关联链接，3 条链接不等于 3 个唯一趋势。普通热点匹配按可见主题观测计数，不把多次观察当多个唯一事件。

**本轮范围外的后续扩展：** 地区热度分布、相关主题、相关查询、多关键词共同归一化比较、可选分类、可选搜索类型、任意起止历史窗口、周期关键词曲线均未形成此采集器可用闭环，不属于本轮中台接入验收失败项。不能将查询字符串拼接、独立查询相加、热点 RSS 代替这些产品。实施需先明确中台 product/options/载荷和读取契约，再补独立适配器、权限与有界真实样本。共同归一化比较必须由同一次上游比较请求产生；相关主题/查询必须有独立来源返回。额外资源和契约确认前不自动扩大范围。

最新契约读取：2026-12-09 15:05 SGT；snapshot `e2dfeb22beaac9b376406abf134deb617cf54444c2f09d028211ee568b716770`。原文与 OpenAPI 保存在证据目录，后续仍先重读最新文档。

## 2. GT-01 历史查询

不启动采集。热点关联链接、普通热点结构化观测、关键词曲线是不同数据产品，应结合 source_name、payload schema 和 measurement 判断。

```http
POST /v1/search/history
```

```json
{"mode":"keyword","query":"OpenAI","source_platforms":["google_trends"],"limit":1}
```

结果在 `results[]`，有 cursor 时加入相同请求体续页；修改条件时删除旧 cursor。保存原文档、原版本引用。无匹配仅表示当前应用可见库没有命中，不代表 Google 无趋势。

复测：两页各 1 条，无重复文档/版本组合；重查首页一致；无匹配词返回空。权限/上游异常不冒充正常空结果。历史查询不自动创建采集任务。

## 3. GT-02 实时当前热点

Consumer 建单，专属 Trends 实时运行器领取，Google Trending Now RSS，保存真实主题/关联链接语义，提交并取得回执，完成固定版本与观察绑定，读取和导出。

```http
POST /v1/live-queries
Idempotency-Key: <本次唯一键；重试复用>
```

```json
{"source_platforms":["google_trends"],"resource_kind":"content","query":"current trends","region":"US","language":"en","max_items":3,"deadline_seconds":180,"conditions":[{"fact_type":"other","name":"searchflow_trends_mode","op":"eq","value":"regional_hotlist"}]}
```

region 选择上游地区，不是关键词的地区热度分布。该模式读取地区快照，query 不代表关键词历史热度筛选；按关键词匹配当前热点使用 GT-04。RSS 标题、关联链接、流量描述依来源保存，不访问出版社全文，不把 RSS 顺序解释为 Google Web 排名。

轮询 `GET /v1/live-queries/{id}`；终态后读取 `GET /v1/live-queries/{id}/results?limit=100`，有 cursor 时续页。结果必须 pinned，并按 GT-06 校验。3 条小样本只证明该次来源数据，不保证地区全量、实时无延迟或稳定唯一事件编号。

复测：用新键创建一份有界任务，核对主题关联链接、原始流量描述、实际观察时间；同键重放复用原编号。429 按 Retry-After 等待，不能换键绕过限流。

## 4. GT-03 实时单关键词历史热度

```json
{"source_platforms":["google_trends"],"resource_kind":"content","query":"OpenAI","region":"US","language":"en","max_items":1,"deadline_seconds":180,"conditions":[{"fact_type":"other","name":"searchflow_trends_mode","op":"eq","value":"keyword"},{"fact_type":"other","name":"searchflow_trends_time_range","op":"eq","value":"today 3-m"}]}
```

入口、轮询、幂等与 GT-02 相同。调用链使用 Google Trends Explore 的 TIMESERIES widget，不是 RSS。

- 仅单关键词；category 固定 0、property 固定空字符串（网页搜索）。不支持自行附加分类或搜索类型，不应默默认为已生效。
- 时间范围仅 `now 7-d`、`today 1-m`、`today 3-m`、`today 12-m`、`today 5-y`；默认 `today 3-m`。不是任意 since/until 查询。
- 地区为上游 geo；本轮实测 US 七日 169 点（小时）、GB 一个月 31 点（日）、US 三个月 92 点（日）、US 十二个月 53 点（周）、US 五年 262 点（周）。共 5 序列、607 点，不是 607 个趋势。时间点按上游 Unix 秒转 UTC，实际粒度以返回时间点差值为准，不统一承诺每天。
- `value` 是 0–100 相对热度指数，`absolute_search_volume=null`。不同独立查询不能拼接成共同归一化比较。
- `has_data=true`、`has_data=false`、缺字段为 null 分开；value=0 不自动表示没有搜索。`is_partial` 保留上游未完整时间段标志。
- 数据采样、归一化由 Google 决定，本采集器没有独立证明绝对量、无采样、固定刷新 SLA 或延迟上限。保留观察时间、来源字段与缓存原始观察时间，不把缓存读取时间冒充新观测。

复测：检查 points 时间递增、UTC、返回区间、point_count、query_parameters 的 keyword/geo/time/category/property；核对源 value/hasData/isPartial。正常空 timelineData 与 HTTP 429、缺 widget、非法点分别处理；不能伪造 0 点曲线。

## 5. GT-04 一次性热点关键词任务

匹配当前 RSS/官方 HTML 可见热点，不是关键词历史曲线，也不是整个历史窗口趋势全集。

```http
POST /v1/collection/subscriptions
```

```json
{"name":"Trends visible snapshot once","mode":"once","source_platform":"google_trends","resource_kind":"keyword","keyword":"OpenAI","language":"en","region":"US","sync_mode":"incremental","max_items":5,"max_attempts":1,"required_capabilities":["identity"],"options":{"trends_mode":"regional_hotlist"}}
```

以创建响应 subscription.id 查询 `GET /v1/collection/subscriptions/{id}/tasks?limit=20`。once 固定回看 24h；未支持任意历史窗口。实际匹配结果受当前快照和发表时间过滤，不足 5 条不自动失败。

新任务保存结构化热点 JSON 为明确标注的文本快照，**非文章正文**；稳定内容与每轮 observation 分离。完成前必须取得 accepted/duplicate、读回原 version 的 platform_payload/文本和本轮 exact snapshot。`partial=true`、`window_complete=false`、`scope_complete=false`、checkpoint_advanced=false，水位保留任务 since，不宣称补齐历史。

复测：OpenAI 小样本应按实际来源交付；随机无匹配词正常返回 0，但仍不是历史全集不存在。源错误、提交失败、读回不符不能被 partial 策略掩盖。订阅创建不承诺 Idempotency-Key 幂等，不能套用实时查询的重放规则。成功后保存 subscription.id 并查询原任务；响应丢失先查已有订阅，不能自动重建。结束后暂停自己创建的订阅。

## 6. GT-05 周期热点关键词任务

使用 GT-04 参数，mode=recurring，加 interval_seconds（60–604800）、可选未来 next_run_at。以每轮 payload 的 since/until 为准。不能用已过去 next_run_at 保证生成指定回看窗口。

1. 创建订阅，等待首轮终态。
2. POST `/v1/collection/subscriptions/{id}/pause`。
3. 核对暂停期间不产生下一轮；在途任务仍需等终态。
4. POST `/v1/collection/subscriptions/{id}/resume`。
5. 核对下一轮和原轮内容、版本、独立观察；结束再次 pause。

保留原 document 身份；相同稳定内容可以复用版本，但新轮观察应独立保留。来源没有稳定事件编号时保存未知，不编造事件 ID。短间隔来源不刷新可能正常 0，不无限重试制造非空。

本轮两组 60 秒订阅各两轮为 0，暂停恢复通过；两份七日订阅各一轮非空，**不等于同一订阅两轮非空**。随后另建真实 `hospital near me` / US 订阅，interval_seconds=1800、max_items=3，限定两轮并自动暂停；实交 1/1，同一 document、两个独立 snapshot，原轮与新轮版本均在第二轮后重新读回导出通过。内容来源变化产生新版本，旧版本未被覆盖。该真实样本补齐 GT-05 证据，而不是修改验收标准。

任务窗口必须读实际 payload：首轮 since=2026-12-09T08:00:29.45618509Z、until=08:30:41.682164127Z；第二轮 since=07:59:29.45618509Z、until=09:00:41.682432951Z。部分观测不推进完整水位，中台第二轮回看仍含原事件并有重叠，不能自行假定每轮只包含最近 1800 秒。返回数量为两次观察，不是两个唯一趋势。

## 7. GT-06 指定版本、观察与导出

以原任务 result.document_versions 和 metric_observations 绑定读取：

```http
POST /v1/versions/batch-get
```

```json
{"items":[{"document_id":"<原任务文档编号>","version_id":"<原任务版本编号>"}],"include_body":true}
```

按 snapshot_id/observed_at 查询 `GET /v1/snapshots`，核对 source_platform、dataset、document、version、本轮时间。需要水合原载荷时使用 `/v1/snapshots/payloads/batch-get` 并验原 hash，不以最新 metadata/current_version_id 替代。普通新格式还验证 observation.task_id 以及 observation.content 与固定内容逐字段一致。

项目工具 `scripts/export_trends_delivery.py`：读取公共 API，先核对应用导出策略，再生成 CSV/JSONL；不启动采集。七日曲线曾触发 CSV 默认 131072 字符解析上限；现按实际编码长度临时提高核验上限，并在 finally 恢复原值。没有截断数据或重新采集，原任务固定版本复验通过。工具 SHA-256：`1d2e20378f1f6983726b41bbc7d075cc47caaa040f1298642bbb8e4ae96ea589`。

```sh
export MARSYOO_CONSUMER_KEY='<Trends 应用 Key；不要提交此行>'
.venv/bin/python -m scripts.export_trends_delivery \
  --subscription cspec_df279580b9bdd183606df8cf8de9c870 \
  --task-id ctask_52c6669b3151f891229e1b331d222bab \
  --output output/trends-retest
```

实时样本可改用 `--live-query lq_b55c2f00d19e8f695a859229f9182b36`，不能同时传 subscription。Key 不同可能无法访问本审计样本，复测应换成自己有权读取的原任务编号。空实时交付缺明确数据集时工具拒绝导出，不能跳过授权检查。

CSV 每格保存 JSON 值；嵌套 payload、snapshot 完整保留，使用时先 JSON 解码。JSONL 每行完整对象，零行不造假。工具写入后反序列化逐字段比较；manifest 记录原任务、pinned 与确切观察数。超过工具有界历史页预算应明确报错，不用另一轮替代。

## 8. 关键结果字段与错误处理

- 热点 `approx_traffic_label` 按原始描述保存，不换算绝对搜索量；ordinal 为该源快照顺序，不代表统一排名。
- 曲线 `measurement=relative_interest_index_0_100`；value、has_data、is_partial、timestamp 和 source_fields 保留。热度 0、无数据 false、缺字段 null 不合并。
- `source_observed_at`、采集完成时间、发布时间、缓存原观察时间各有语义。未知刷新周期/延迟不得写成实时 SLA。
- 普通热点 `schema_version=searchflow-trending-now-content-1`，观察为 `searchflow-trending-now-observation-1`。结构化 body_text 不是网页正文；稳定内容排除本轮 received_at/响应 hash/行号等观察上下文。
- 原任务 document_versions 是固定内容，metric_observations 是本轮观察；两者都需匹配。多轮数不等于唯一趋势数。
- 正常无匹配返回 0 与明确范围限制；`trends_rate_limited`、trends_http_*、trends_invalid_point、trends_timeseries_unavailable、读回不符分别为错误，不冒充空结果。
- 429 按 Retry-After 有界等候；401/403 核对 Key 和路由；不支持参数明确拒绝。普通快照的历史覆盖未知不能据此声称失败或全量，应查真实完成范围；真实源故障仍失败。
- 本轮零 max_items 被中台 400 拒绝，原幂等键更改请求返回 409。category 数字被类型校验 400 拒绝；改为契约合法字符串后，运行器明确 failed/invalid_trends_conditions，没有用默认分类静默继续。失败记录保留，不属于已支持分类功能。

## 9. 本轮中台接入真实验收

日期：2026-12-09。仅本次 US/en 热点、US/GB 五种固定范围单词曲线、普通热点匹配样本。

| 功能 | 结论 | 样本与证据 |
| --- | --- | --- |
| GT-01 历史查询 | 通过 | 两页各 1、原首页重查、无匹配空列表；google_trends-history-acceptance.json |
| GT-02 实时热点 | 通过 | 3 条关联链接，3 固定版本、3 确切观察及 CSV/JSONL 逐字段核对；trends-hotlist-3-*、verified-exports/ |
| GT-03 实时关键词曲线 | 通过 | 五范围 5 序列共 607 点；随机词正常空；原时间/value/hasData/isPartial、UTC、参数、固定版本、观察与导出核对；trends-all-ranges-r2.log、saved-evidence-audit.json、trends-keyword-empty-* |
| GT-04 once 热点匹配 | 通过 | max5 实交 1，随机词 0；强制原版本和本轮观察读回，保留 partial 与未推进水位；trends-fixed-once-5-r3-*、trends-fixed-empty-* |
| GT-05 周期热点 | 通过 | 同订阅 1800 秒两轮各 1 条，暂停恢复、最终暂停、原水位、同文档新观察、两轮原版本/观察导出均核对；另有两组各两轮 0。证据 trends-recurring-observed-window-*、saved-evidence-audit.json、verified-exports/ |
| GT-06 指定读取/导出 | 通过 | 初批 7 个交付（含空任务），追加五范围和同订阅两轮原版本/观察；大字段修复后原任务完整导出；export-real-verified.log、trends-all-ranges-r2.log、verified-exports/ |

追加核验：两份七日订阅各 2 条，2 个重复内容文档身份相同、独立 snapshot，稳定内容相同时复用原版本。新增观察后重新读取/导出最终 once 原任务及两份七日原任务，均与原固定版本和原观察绑定。正常空曲线的实际请求 classification=empty、HTTP200、error_code=null、points=[]，不是限流或故障。证据 `saved-evidence-audit.json`、`old-delivery-preservation.log`、`trends-keyword-empty-journal-audit.json`、`api-boundaries.json`。分类拒绝业务编号 `lq_d3c83cc3d01b507d3ab5c9edc0970f06`。

非空周期业务编号：订阅 `cspec_c4dc60f5aee2caec6ace5cbd885292fb`；首轮 `ctask_e7a366740f71f1b746deb10ce5dd066b`；第二轮 `ctask_71f83e6afb55a697a90d1d5c50ba3ede`。两轮引用同一 `doc_a727933b279986b5555ad2f4cf3e309e`，独立观察分别为 `snap_2983f787da625522443ce9352c88ce76`、`snap_2227140eb361f6ca40bcc21a72419c86`。后续读取两轮旧/新版本和导出均通过，最终订阅 paused。热点实时另实测每页 1 条共 3 页，与原交付固定版本集合完全一致，无重复或漏项，证据 trends-hotlist-3-pagination.json。

主要业务编号：US 曲线 `lq_b55c2f00d19e8f695a859229f9182b36`；热点 `lq_0988e41e09bc73eba84d5d74ca89a66b`；GB 曲线 `lq_65b7804ab2f03c9ca9eedd9733f83de4`；空曲线 `lq_100535bb2f1db0424b535a33177a3ed1`；最终 once `ctask_52c6669b3151f891229e1b331d222bab`；七日首轮 `ctask_05bdab73ead7d89a65ae6be52f9babdc`、`ctask_c814643188ae5febefa652dc02cb879e`。

部署：实时仅 keyword_trends.py 校验 hasData，SHA-256 `bafb88db4369ab144647bc1b7a9d42f914a1540c0a75db822fdc4635002e8002`。普通运行器仅从冻结版本移植 runtime/sources 的 Trends hooks 与新 trends_observation_delivery.py，未夹带 News/Web 改动。生效摘要及回退在 trends-followup-deployment.json；新策略仅新领取任务快照，不追改旧任务。

失败现场保留：历史覆盖未知被误报失败、私密文件属主导致不可读、旧空文本版本复用导致载荷读回不符，均已定位并修复复验，不删除或重写旧任务。私密文件保持 600、UID1000，启动前检查可读性。

新增范围业务编号：七日 `lq_a4b3d71750f844b23db0244f9a742cff`；十二个月 `lq_0de8fd968b67e59458101211c43a03a7`；五年 `lq_a54d9f60676f5a91d97f4e4b80b64e7b`。七日原始导出失败保留在 trends-all-ranges.log，修复后的原版本复验见 trends-all-ranges-r2.log。

回归：两通道核心 255 passed、156 subtests、0 skipped；最终四模块定向回归 40 passed、33 subtests；大字段及观察回归 21 passed、16 subtests。不同回归有重叠，不相加。不能把单测数量当成完整生产验收。证据根目录为项目 `output/maps-trends-acceptance-20261209/`，最新响应在 evidence/，导出在 verified-exports/。4 个 Maps 和 10 个 Trends 自建订阅均 paused，三个运行器无在途，全局采集、正文、旧上传/领取保持 false；最终快照见 evidence/final-probe.json。未提交、推送或合并 Git。

未验证边界：全部语言/地区组合、来源刷新延迟、上游采样稳定性和全体旧记录独立比较。来源候选快照中最新事件起始距观察约 19 分钟，这只是事件年龄，不是独立实测的刷新延迟。上述范围外产品需另行确认契约与实施范围；本轮结论只覆盖已经接入并完成验收的 GT-01 至 GT-06。
