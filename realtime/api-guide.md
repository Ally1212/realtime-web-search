# SearchFlow 数据 API 接入指南

接口地址为 `https://google.veilo.dev`。演示站使用同一把 Key 登录工作台和调用数据 API。登录后，「API 工具」里的命令会自动带入这把 Key。以下文档示例从 `SEARCHFLOW_API_KEY` 环境变量读取 Key。

## 1. 查询与下载已有数据

先运行这条命令。它读取一条公开历史记录，不创建采集任务。

```sh
BASE=https://google.veilo.dev
curl -fsS "$BASE/v1/data/requests?scope=public&source=google_web&limit=1" \
  -H "Authorization: Bearer $SEARCHFLOW_API_KEY"
```

| 操作 | 接口 | 下一步 |
| --- | --- | --- |
| 查历史记录 | `GET /v1/data/requests` | 从 `requests` 取 `request_id`。用 `scope=own` 查当前空间的历史。翻页时将 `next_cursor` 作为 `cursor` 传回，并保留原筛选。 |
| 读历史结果 | `GET /v1/data/requests/{id}` | 用 `request_id` 填入路径。结果在 `request.occurrences`。 |
| 下载历史结果 | `GET /v1/data/requests/{id}/export` | 指定 `format=csv` 或 `format=jsonl`。 |

```sh
curl -fsS "$BASE/v1/data/requests/$REQUEST_ID/export?format=jsonl" \
  -H "Authorization: Bearer $SEARCHFLOW_API_KEY" -o results.jsonl
```

## 2. 采集网页、新闻和趋势

```sh
curl -fsS "$BASE/v1/search" \
  -H "Authorization: Bearer $SEARCHFLOW_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: REPLACE_WITH_REQUEST_KEY" \
  -d '{"query":"sodium ion battery","source":"google_web","region":"US","language":"en","max_items":10}'
```

| 操作 | 接口 | 下一步 |
| --- | --- | --- |
| 提交单笔 | `POST /v1/search` | 返回 `202`，保存任务 `id` 和 `poll_url`。 |
| 批量提交 | `POST /v1/search/batch` | 请求体为 `{"searches":[{"query":"solar cells"},{"query":"wind turbines"}]}`。每批 1–20 笔，整批受理或回滚。 |
| 查任务状态 | `GET /v1/jobs/{id}/status` | 也可直接用 `poll_url`。完成后响应给出 `data_url` 和 `export_url`。 |
| 读任务结果 | `GET /v1/jobs/{id}/data` | 返回原始结构化数据与覆盖信息。 |
| 下载搜索结果 | `GET /v1/jobs/{id}/export` | 用 `profile=full` 保留完整字段，用 `format` 选 CSV 或 JSONL。 |

新请求来源取值包括 `google_web`、`google_news` 和 `google_trends`。网页默认尝试前 11 页，最多交付 100 个去重链接，实际数量取决于来源和结果覆盖。`google_images` 新采集已退役，单条和批量提交均返回 `410 google_images_retired`，不预留搜索额度；已存图片仍可按原权限读取与导出图片 URL、来源页及尺寸。趋势 `keyword` 模式返回词条热度曲线，`regional_hotlist` 返回地区热榜。

状态 `queued` 表示排队，`running` 表示执行。到 `succeeded` 后读取结果。遇到 `failed` 或 `cancelled`，查看 `error_code` 与 `charged`。

### AIAPP-124 实时候选接口（尚未生产验收）

以下为本地候选实现，不属于当前生产可用性承诺；真实正常美区搜索的 8 秒目标和中台 Credits 仍未验收。不要把 `202` 受理当作搜索结果已返回，也不要把本地用量单位当作中台积分。

| 操作 | 接口 | 结果与边界 |
| --- | --- | --- |
| 实时网页 | `POST /v1/google/serp/query` | 请求字段为 `query`、`region`、`language`、`max_items`（1–20）；已采到结果返回 `200`，否则持久化后返回 `202` 和 `run_id`，后台另做中台入库。 |
| 批次网页 | `POST /v1/google/serp/batch` | `{"searches":[{"query":"solar cells"}]}`，最多 100 词，返回 `202` 和 `batch_id`。与原 `/v1/search/batch` 的 20 笔限制分开。 |
| 读实时结果 | `GET /v1/google/serp/{run_id}` | `result_ready` 与 `persistence_status`、`readback_verified` 分开；取得结果不代表中台固定版本已读回。 |
| 读批次 | `GET /v1/google/serp/batches/{batch_id}` | 按提交顺序返回本空间任务，不创建新搜索。 |
| 读 PAA / AIO | `GET /v1/google/paa?run_id=...`、`GET /v1/google/aio/citations?run_id=...` | 只读已存模块观测；来源未提供、未展开或失败保留 `unknown`，不是零结果。 |
| 读联想词 | `GET /v1/google/autocomplete?run_id=...` | 独立模块采集状态在 `autocomplete_status`；等待时 `202`，终态 `200`。GET 不发起采集；建议顺序不是搜索量。 |
| 读趋势序列 | `GET /v1/google/trends/series?job_id=...` 或 `?request_id=...` | 读取原有关键词趋势任务或有权限的已存请求，两种编号只选一种；不通过 GET 新建采集。 |

关键词趋势仍从 `POST /v1/search` 创建，例如 `{"query":"sodium ion battery","source":"google_trends","region":"US","language":"en","trends_mode":"keyword","trends_time_range":"today 3-m"}`。原 Google 域服务使用 `term`、`geo` 等参数的同名序列接口保留；上述按任务读取的模式必须带 `job_id` 或 `request_id`。

趋势值是该词、地区、时间窗口内的 0–100 相对指数，不是绝对搜索量，不跨窗口拼接尺度。`has_data=false` 的展示值为 `null`，原始零值保留在 `source_value` 和 `source_fields`，CSV/JSONL 仍完整保留源点。模块 GET 不额外发起扣费；父搜索的真实 Credits 状态以中台账单为准，未知时保持 `null`。

联想词在主 SERP 快照发布后异步采集，不阻塞主结果读取。主结果保持原快照不变；上传中台的记录另附 `autocomplete_collection`，纳入固定版本校验。传输结果未知或服务重启时不自动重放联想词来源请求。

候选运行器新增全站共享 USD 日预算保护（最高50美元），固定成本与所有已接入通道的调用上界共用额度。策略/报价只能由受信操作员配置，客户请求不能覆盖费用或重置计数。`search_budget_not_configured`、`search_cost_unverified`、`search_budget_disabled`、`search_daily_budget_exceeded` 表示下一次来源调用被预算拒绝，不是“Google没有结果”，也不代表同一任务此前没有发生调用或费用；等配置或预算恢复后再提交新任务，不要轮换客户Key绕过限制。`search_budget_unavailable` 表示账本故障或锁等待超限，禁止新增调用，但不能据此认定此前在途来源没有执行或没有费用。缓存和历史只读不新预留来源费用；未知来源费用跨日保留。该账本不是用户Credits账单，付费新域/GEO通道和生产真实成本仍待整体验收。

SerpAPI Trends、AI Mode、AIO 与 Google Ads 关键词量的候选执行器，现对单次调用、AIO 二次展开及显式重试分别预留同一全站账本；禁止只在重试模式检查预算。原生绑定必须配置获准的每次调用费用上界，币种必须为 USD，不自动换汇。`search_currency_unverified` 或 `search_budget_legacy_unreconciled` 表示币种或既有账本关联未核验，不能继续调用。供应商真实账单独立持久化，不因结果保存失败、取消或用户退款而清零；来源未知账单继续保留上界。预算配置不是供应商许可或采购授权，这些候选通道尚未完成真实来源与生产验收。

## 3. 采集地图商家

```sh
curl -fsS "$BASE/v1/google/local/jobs" \
  -H "Authorization: Bearer $SEARCHFLOW_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: REPLACE_WITH_REQUEST_KEY" \
  -d '{"mode":"text","query":"coffee in Singapore","language":"en","max_places":5}'
```

| 操作 | 接口 | 下一步 |
| --- | --- | --- |
| 提交地图任务 | `POST /v1/google/local/jobs` | 返回 `status_url`、`results_url`、`export_url` 和建议轮询间隔。附近搜索可用 `mode=nearby`，并提供 `included_type` 与城市或坐标。 |
| 查状态 | `GET /v1/google/local/jobs/{id}` | 完成后再读结果。保存期限以 `result_expires_at` 为准。 |
| 读取商家 | `GET /v1/google/local/jobs/{id}/results` | 返回同一次任务生成的商家快照。 |
| 下载商家 | `GET /v1/google/local/jobs/{id}/export` | 指定 `format=csv` 或 `format=jsonl`。 |

## 4. 定期同步已有数据

订阅读取已有数据，可用 `start_mode=now` 同步创建后的新记录，或用 `start_mode=history` 补领历史。每批数据保存后再确认接收。

| 操作 | 接口 | 下一步 |
| --- | --- | --- |
| 创建订阅 | `POST /v1/data/subscriptions` | 保存订阅 `id`，新订阅默认暂停。 |
| 启用订阅 | `POST /v1/data/subscriptions/{id}/resume` | 请求体发 `{}`。 |
| 拉取一批 | `POST /v1/data/subscriptions/{id}/pull` | 请求体发 `{}`。保存返回的 `batch_id` 和 `sha256`。无批次时按 `next_poll_at` 等待。 |
| 下载该批 | `GET /v1/data/subscriptions/{id}/batches/{batch_id}/export` | 指定 `format=jsonl` 下载。 |
| 确认接收 | `POST /v1/data/subscriptions/{id}/batches/{batch_id}/ack` | 请求体发 `{"sha256":"上一步返回的摘要"}`。确认后才推进进度。 |

## 调用规则

- 创建接口要求 `Idempotency-Key` 时，为每笔创建生成一个唯一的编号。只在重试同一请求时沿用原编号和原请求体。
- 路径里的 `{id}` 取上一步返回的编号。历史、采集任务和订阅各用自己的编号。
- `400 / 422` 检查参数，`401` 检查 Key，`404` 检查编号和所属空间，`409` 检查任务是否就绪或幂等键是否冲突，`410 google_images_retired` 表示图片新采退役，`429` 按 `Retry-After` 等待。
- 在「API 工具」查看这 17 个接口的参数与示例，或下载 `/v1/openapi.json?catalog=data` 供程序使用。
