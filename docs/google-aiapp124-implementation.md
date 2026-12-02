# AIAPP-124：Google 实时搜索改造与验收

2026-11-30 最新进展见本文末尾「代理恢复后的真实搜索与链接解析优化」。原异步入口实单交付成功。实时版链接解析优化已通过本地集成测试，尚未上线。

2026-11-29 生产记录见 `docs/google-aiapp124-proxy-admission-2026-11-29.md`（已发布代理库存预检与未知提交保护；真实公网缺代理请求 0.7159 秒明确失败，不创建中台查询，本地 charged=0/used 不变/reserved=0；239 项定向回归与正式镜像发布前后各 37 项通过）。此前为 `docs/google-aiapp124-authorized-2026-11-29.md`（原 48 小时续期、域名标签及终态归属）、`docs/google-aiapp124-standard-body-2026-11-29.md`（标准正文）、`docs/google-aiapp124-first-page-2026-11-29.md`（首页保护）及 `docs/google-aiapp124-public-api-tranco-2026-11-29.md`（公开契约与独立 Tranco 日更）。当日核验供应商 503、中台正文 403。下文历史“未发布”等状态须结合后续部署记录读取。

## 目标与依据

本任务按 AIAPP-124 的完整目标推进；本文件不是完成声明。任务未设置截止日，不以现有测试通过代替真实验收。

- Plane：<https://plane.xinzhiaigc.com/overseas/projects/35c7f2c6-02d2-41a1-9249-c72f6bfc1f96/issues/70af2349-4dbd-4890-9fd6-ed7f8696b60f>。
- `YYKJ-AI/datacenter` 工程规格 `DC-V2-T03`，Git blob `26c029e79e31ea8479f29f83d14041514c02f73f`。
- Google 数据需求 v1，Git blob `52c1c8395595bfc73ffbaa91f2142f9a85fdf933`。
- 通用质量契约 GEN-01～18，Git blob `b419e2a4500e4135598de9671d31a7e41f9d5bde`。

工程规格将“标准正文”明确为 Top 20 的真实 `title + domain + snippet`，不是抓取出版社全文。不得为满足完整率填充缺失摘要。同步请求正常路径必须在 8 秒内返回真实结果；上游偶发超时可按规格返回 202 和持久化 run_id，不得把 202 算作正常实时返回达标。

## 分阶段出口

| 阶段 | 必须完成的内容 | 验收证据与当前状态 |
| --- | --- | --- |
| 1 首页完整性与标准正文 | 首屏验证码、403、空结果或地区漂移失败且不以后页替代；两条中台入口均失败结算；真实标题、域名、摘要写正文并明确文本性质 | 首页保护及标准正文生成均已最小发布；正式模拟测试及 126 条历史消息构建校验通过；真实端到端时延、地区、正文入库读回与账单仍待验收 |
| 2 同步实时与异步入库 | `POST /v1/google/serp/query`、超时 202、`GET /v1/google/serp/{run_id}`；最多 100 词 batch；幂等、租户隔离、重启恢复、24h 缓存；同步返回不等待中台回读 | 实时任务先本地采集再异步创建中台任务，已纳入本地 HTTP 和 PostgreSQL 回归。真实 8 秒、24 小时热缓存及账单待验收 |
| 3 地区与数据能力 | 代理出口与 gl/hl、最终搜索主机一致；Top 20、PAA、Autocomplete、AIO 引用、Trends 序列；Tranco Top 100K 每日更新与论坛标记 | 独立 Tranco 日更及两条 Web 路径的版本化标签已上线，126 条历史消息构建校验通过，真实固定版本读回未验收；出口与最终 URL 校验尚未成对上线，真实完整模块数据未完成 |
| 4 GEO、预算与图片退役 | ChatGPT Search、Perplexity、Google AIO 合规真实通道；提及品牌及引用；共享每日 50 美元硬预算；新图片任务下线但历史保留；News 解包回归 | 图片新采退役及公开 API 契约已发布，历史读取/导出通过；GEO、共享预算及真实通道未完成，不以普通模型回答冒充搜索 |
| 5 端到端验收与发布 | 隔离回归、负例、真实 US/en 时延、首页验证码 <5s/零扣费、真实中台固定版本读回、GEN 质量抽样与回滚 | 安全/契约切片已分次发布并保留回退；整包实时搜索与全链路验收仍未完成 |

## 第一阶段实现范围

### Plane 原文复核（2026-11-28）

通过海外 Plane 只读 API 重新核验，AIAPP-124 仍为 Todo、高优先级、未设置截止日。任务明确要求正常 US/en 搜索 8 秒内返回、不漂移、Top 20 正文完整率 ≥98%；模拟首页验证码时 5 秒内失败、零积分、绝不返回后页替代结果。工程验收表另有正常路径 `<10s` 的较宽表述，本实现以任务正文及 `DC-V2-T03` 的 8 秒要求为准。

“禁止第 2 页”针对首页失败后的替代拼凑，不是一律禁止正常继续采集第 2 页；首页成功后采 Top 20 属于明确需求。标准正文按工程规格为真实 `title + domain + snippet`，不需要恢复出版社全文抓取，也不能编造摘要补足 98%。正常深采默认 11 页仍是独立范围。

- `live_collection.check_web_first_page` 在恢复重试前、重试后与交付前检查首页。缺首页成功记录时不能交付后页。
- 私有 Web 任务在发现首页验证码或空结果后停止后页抓取。历史全站供给仍保留原页数配置；未开启自动采集。
- `serp_page1_blocked` 属于终态采集失败，不进入网络错误的重试等待。现有失败结算链路先上报中台失败，再释放本地请求预留；真实中台退费仍需现场核验。
- 两条中台入口显式启用搜索摘要正文投影；旧调用默认行为不变。仅在真实标题、域名、摘要全部存在时声明 body；事件身份与旧无正文表示分开，固定版本载荷包含文本以供核验。

## 已执行验证

2026-11-28 本地：

```sh
.venv/bin/python -m pytest -q tests/test_web_live_retry.py tests/test_google_live_acceptance.py tests/test_discovery.py tests/test_middle_live_runtime.py tests/test_middle_ingest.py tests/test_google_serp_delivery.py
```

结果：126 passed、36 subtests passed，0.60 秒，无跳过。这些测试含模拟上游和中台调用，不能证明生产时延、退费、出口地区或真实 1,000 条质量门槛。

随后启动仅监听本机 `127.0.0.1:55474` 的临时 PostgreSQL 17（UTF8），补充失败结算真实数据库测试：重复上报首页失败后，`sf_jobs.charged=0`，配额 `used=0/reserved=0`。包含 `test_product.py` 的第一轮为 146 passed、36 subtests passed，2.75 秒。

扩大回归曾发现图片注册被错误附加 body 能力（1 failed、235 passed），已修复为由运行器显式启用，保留独立图片采集器的原能力声明。修复后重新运行：

```sh
TEST_DATABASE_URL=postgresql://127.0.0.1:55474/postgres .venv/bin/python -m pytest -q tests/test_middle*.py tests/test_product.py tests/test_google_live_acceptance.py tests/test_web_live_retry.py tests/test_discovery.py tests/test_google_serp_delivery.py tests/test_google_middle_export.py
TEST_DATABASE_URL=postgresql://127.0.0.1:55474/postgres .venv/bin/python -m pytest -q tests/test_free_google.py
```

分别为 211 passed、104 subtests passed（81.24 秒），以及 25 passed、16 subtests passed（0.51 秒），均无跳过。两轮不是全仓库回归或公司 CI。

## 下一阶段的现场依据

2026-11-28 只读核验生产运行器 `searchflow-middle-live-1` 和现有 OpenSERP 容器运行中。运行器环境中与供应商有关的配置名只有自建 OpenSERP 相关项，未发现 Serper、SerpAPI、DataForSEO 或 Perplexity 环境配置。此检查不证明其他获准配置文件不存在；尚未认定合规外部搜索通道已开通，也未调用收费服务或采购。

原 OpenSERP 响应包含请求身份、引擎、页码及结果，但当前客户端未强制核验最终 Google 搜索主机和实际代理出口国家。地区验证不能只检查请求参数；第二、三阶段需补足上游观测证据并保持安全侧失败。

## 第二、三阶段本地实现（2026-11-28）

- 新增 `POST /v1/google/serp/query`、`GET /v1/google/serp/{run_id}`、最多 100 词的原子批次、批次顺序查询及 OpenAPI。复用客户鉴权、幂等和租户额度，但将中台 Credits 与本地用量单位分开；真实 Credits 账单没有证据时保持 `null`，不以本地 `charged=0` 冒充中台退款完成。
- 实时表使用 `sf_google_realtime_serp_runs` / `sf_google_realtime_serp_batches`，避免与既有分析投影 `sf_google_serp_runs` 冲突。实时范围最多两页，普通深采的任务规格仍为 11 页。
- 采集结果和待上传的完整消息在同一事务提交，解决先暴露结果、崩溃后却没有恢复消息的窗口。重启复用已保存事件键，不因 Tranco 日更重建已提交载荷。结果可用、入库中、固定版本读回验证、入库失败分别展示。
- `GET /v1/google/paa?run_id=...`、`GET /v1/google/aio/citations?run_id=...` 只读取本空间已保存的模块观测。普通链接不当 AIO 引用；缺检测能力或未完整展开仍返回 `unknown`，不能当零引用或完整采集。

### Tranco 与 UGC 标记

`google_serp_domains.py` 从官方 `https://tranco-list.eu/top-1m.csv.zip` 读取完整前 100,000 名，校验排名连续性、重复域名、源文件时间和下载/解压大小，再原子替换本地快照。来源太旧、榜单损坏或缺文件时，`is_low_authority_domain=null`，不是把所有域名当弱站。

固定的 35 域 UGC 表版本为 `searchflow-ugc35-1`，含任务点名的 Reddit、Quora、Medium、V2EX。匹配明确的域及其子域，不把 `reddit.com.example.net` 当 Reddit。当前采用 Tranco 排名域的子域继承规则；它是指定榜单的客观标签，不等同人工内容质量判断。

实时 `organic_items[]` 输出排名、标题、摘要、域名、Tranco 名次、UGC/弱站标记和快照证据。派生分类保存在各 occurrence 内，随中台固定版本一起校验；不会在读取旧结果时套入新榜单。`compose.yaml` 的 `middle` profile 新增独立 `tranco-refresh`：启动后刷新，之后每天 UTC 00:05 刷新，失败 15 分钟后再试；本轮未启动生产服务。

官方真实下载验证：来源时间 `2026-11-27T22:20:52+00:00`，归档 SHA-256 `67510327a9d82cd67787906bbc358a8540198d19384d3a3920fb3c18994a22d6`，解析 100,000 域。读取该版本时 `google.com` 为 1、`reddit.com` 为 112；未上榜域名返回 `tranco_rank=null` 及 `is_low_authority_domain=true`。这是榜单解析验证，不是搜索结果质量抽样。

### 出口地区的新现场证据与修复

2026-11-28 UTC 11 时段，通过生产 `searchflow-middle-live-1` 现有凭据隐藏 relay，对缓存中的 **53 个 private 代理记录**逐一进行固定 HTTPS 国家查询：其中 **2 个返回 US、2 个返回 JP**，其余覆盖多个国家。这里数的是代理记录，不是已证明互不重复的 53 个出口 IP；上述库存探测没有发起 Google 搜索，也没有修改生产开关、任务或数据库。

这证实不能把代理池当纯美区，也不能把 `gl=us` 当出口国家证明。新增流程：

1. 运行器独立后台库存探测仅向 `https://api.country.is/` 发送出口查询，不发送用户搜索词；1 小时缓存仅保留国家、时点及脱敏出口指纹，不保存代理凭据或明文 IP。
2. 实时搜索仅选择已观测为目标国家且未过期的出口，筛选优先于 sticky 绑定；库存未知或不可用时安全侧失败，不退回随机出口。
3. 搜索前沿同一 relay 预检出口，搜索后核验上游实际最终 Google URL、`q/gl/hl`、主机及 `start` 页偏移。首页被跳成 `start=10` 不能被上游 `page=1` 回显掩盖。
4. `patches/openserp-google-observed-url.patch` 为当前服务器源码增加 `meta.search_observation.final_url`：browser 路径取 `page.Info().URL`，raw 路径取实际 HTTP `res.Request.URL`；不从请求参数合成成功证明。Python 侧再绑定独立出口证据。

本地直连出口查询实测返回 SG，验证了探测器的真实 HTTPS 通路；它不证明生产美区搜索达标。上游补丁和严格客户端必须成对发布，旧 OpenSERP 不提供最终 URL 时会明确失败。本轮仅从服务器只读取得源码、在 `/tmp` 副本修改和测试，未替换生产二进制或重启生产服务。

随后在 `2026-11-28T11:24:33.489529+00:00`，另做 **1 次明确 US 出口的原生 OpenSERP 单页诊断**：`sodium ion battery`、`start=0`、`limit=10`、`US/en`、features 开启、不抓正文。客户端在 **8.041 秒**遇到 `ReadTimeout`，没有得到可验收的成功结果；上游后续完成与否未知，没有重试。这次没有创建 SearchFlow 任务、改变采集开关或进行中台入库；不是两页 Top 20 完整测试，也不足以判断耗时来自上游、排队还是其他环节。它明确表明目前不能宣称真实 8 秒链路达标。

### 已执行的阶段验证及边界

- 原增量复验：169 passed、23 subtests；覆盖实时 API、地区、模块视图、Google API 和中台运行器。
- Tranco/事务/HTTP 联调阶段：129 passed、21 subtests；包含一条真实本地 HTTP server → 鉴权接口 → PostgreSQL → 运行器 → 模拟上游/中台的联合验收。正常返回不等待读回；首页 CAPTCHA 即使已存第 2 页也返回失败；新服务实例读到同一观测；模拟固定版本读回后入库状态变为 verified。
- 上游补丁在服务器同版本源码副本上通过 `go test ./core ./google -run 'TestSearchObservation|TestGoogleParseHTMLFixtures|Test.*Envelope' -count=1`；JSON 测试事件计 15 项通过、0 失败、0 跳过。补丁在未修改的源码副本上 `git apply --check` 退出 0。
- 出口预检及相关单测第一轮：61 passed、19 subtests；后续又补首页偏移、库存筛选与生命周期用例，最终回归结果另记。
- 中间扩大回归：383 passed、126 subtests（146.66 秒），0 跳过；随后追加了按国家选出口与页偏移检查，不能把这个较早结果当最终版本全仓回归。
- 最新版本扩大回归：**407 passed、131 subtests，0 failed、0 skipped，146.75 秒**。覆盖 `test_google_serp*.py`、旧 Google API、中台相关、产品、免费 Google、首页验收、重试、发现、News 解包、Trends 及代理池。日志 `/tmp/searchflow-aiapp124-final-stage23-regression.log`。首次扩大复跑暴露旧运行器测试夹具没有初始化 `proxy_pool`，已补齐夹具并 mock 库存探测，之后整组重跑通过；没有削弱生产地区校验。
- `git diff --check` 和 `docker compose --profile middle config --quiet` 均退出 0。没有触发公司 CI，不能提供或冒称公司流水线报告。

以上使用临时本机 PostgreSQL 17 `127.0.0.1:55474` 和每例隔离 schema；Google 搜索及中台外部交互在联合测试中有模拟。它们不构成生产 8 秒、真实中台积分、真实前 20 条完整率或千条 GEN 样本的验收。

## 尚未关闭的整体验收项

以下按原任务及 `DC-V2-T03` 保留完整范围；“本地已测”不等于“生产通过”。2026-11-28 再次核对了已保存的真实来源证据、当前代码与正式接口回放，没有为凑通过数量新跑模拟批次或新建外部搜索。

| 必须交付的要求 | 现有证据及状态 | 关闭该项仍需的证据 |
| --- | --- | --- |
| 正常 US/en 单词搜索 8 秒内返回 200 | 未通过：真实客户端 8.041 秒超时；服务端最终 23.150 秒、8 条。其他短时探针是 soft block/403，不能算成功 | 固定候选版本的正常真实请求在 8 秒内返回结构化结果；202 只算受理，不算正常达标 |
| 目标国家、语言及首页身份不漂移 | 本地出口预检、最终 URL、gl/hl/start 校验已测；真实 US 代理库存核验不证明成功搜索 | 与上游观测补丁成对部署后，正常搜索的实际出口、最终 URL 与位置条件一致 |
| 首页验证码 5 秒内失败、零积分、禁止后页替代 | 本地失败路径、零本地用量及前置拒单已测；没有真实完整中台账单验收 | 网站及 API 负例均在 5 秒内返回明确失败；核对真实中台无预留或已退回，后页不交付 |
| Top 20 标题、域名、摘要正文完整率 ≥98% | 标准正文投影本地已测；尚无达到规模的真实 Top 20 样本 | 固定样本逐项核验 title/domain/snippet 与正文一致，缺失不补造，报告分子分母 |
| 同步结果不等中台回读，后台异步持久化及固定版本下载 | 本地队列、重启恢复、隔离和原子发布已测；旧版本 3 链接现场闭环不证明新候选通过。当前真实历史响应离线回放仍被候选客户端拒绝 | 正式查询/任务/数据集范围契约对齐后，在新候选上取得真实回执、固定版本及下载深比较 |
| 最多 100 词批量受理、幂等、租户隔离 | 已有真实本地 PostgreSQL/HTTP 联合测试，但上游仍为模拟 | 在最终候选与获准测试范围内验证批次、源调用及中台账单，不拿 mock 当现场结果 |
| PAA 与 AIO 引用完整采集 | 已存模块视图和原生候选解析已测；缺真实完整通道验收 | 获准来源的真实提问/引用观测与保存、展开状态、固定版本逐项核对 |
| Autocomplete | 真实 US/en 单次 10 条、3.908 秒；尚未生产交付验收 | 正式运行器保存与中台固定版本读回，不将建议排序当搜索量 |
| Trends 时序 | 真实 SG 93 点，并经本地 HTTP/CSV/JSONL 深比较；不是 Search 千条样本 | 正式批准条件下的来源、窗口/尺度、缺失语义及中台读回一致 |
| Tranco Top 100K 每日更新、35 域 UGC 标记 | 真实榜单解析和本地分类已测；每日刷新服务未生产启用 | 正式刷新、失败/过期行为、版本化标签及固定快照读回 |
| Google AIO、ChatGPT Search、Perplexity 三引擎 GEO | 未完成真实来源与完整评测接口；通道枚举和普通模型回答不算交付 | 获准搜索通道、品牌提及/有序引用、请求/读取、入库和每引擎积分回执 |
| 24h 热缓存与新查 5／缓存 1／GEO 2 Credits | 未完成：本地用量不是 Credits；现有幂等复用和 campaign 内 discovery 缓存不是此项交付 | 正式缓存与钱包契约、受信账单，以及 24h 边界/隔离/并发/失败释放验证 |
| 全搜索共享 ≤50 美元/日 | 本地全站账本及单次/展开/重试门禁已测；没有真实生产成本报价及全通道现场证明 | 批准的成本上界和固定成本、所有运行器共用同一账本、真实账单与熔断现场核验 |
| 图片新采集退役、历史保留 | 本地准入、恢复、旧租约门禁和历史导出已测；生产仅有只读基线 | 配套发布后，新请求 410/零预留，旧任务终态回执与历史权限/下载通过 |
| News 解包不回归 | 已有解包与既有流程回归；不据此声明其他模块或千条质检通过 | 最终候选的真实新闻跳转/发布者来源语义及导出核对 |
| `validation_raw` ≥1,000 条 GEN-14 质检 | 未完成；93 个趋势点、单次来源探针、重复查询及模拟记录均不能补这个分母 | 获准 staging 数据集的真实新采样本、空正文 <1%、重复 <3%、未来时间 0、关键字段门槛及真实回读证据 |

网站原快速请求和新实时 API 都在验收范围内；不能仅让新端点严格而保留旧入口的地区漂移或后页替代。正常深采 11 页仍是独立范围，不能为实时验收缩减。生产发布需要按明确授权冻结文件清单、备份及回滚，不部署整个脏工作树，不为测试启用自动采集、出版社正文或旧 Whale 开关。

当前必须先解开的外部依赖是中台正式范围/缓存/钱包契约与受信集成入口，以及可合法执行真实 SERP/AIO/GEO 验收的来源及成本依据。缺这些条件时，只新增空接口、另造本地积分、放松范围校验、把合成记录充作千条样本或反复触发验证码，都不会使原目标成立。等待所需入口期间保留目标未完成状态，不自行扩大采购、发布或管理员权限。

## 实时预采解耦与上游诊断（2026-11-28，继续）

- 增加独立实时预采队列：先本地采集、保存快照，再异步创建和领取中台任务；预采首页失败在尚未请求中台预留时输出零 Credits。重启后的入库按 request ID 和原始 occurrence hash 匹配已存快照。普通非实时任务只在新建 campaign 时绑定平台任务，避免破坏已有恢复路径。
- 客户取消在行锁内保留最新中台绑定，避免取消前读到旧 response 后覆盖并发创建的 query ID。增加真实 PostgreSQL 竞态回归。实时预采线程退出时等待在途任务结束，之后才释放运行器 leader 连接。相关定向验证先得 61 passed、2 subtests；新增取消竞态用例后的扩大回归为 **372 passed、131 subtests，0 failed、0 skipped，87.75 秒**。外部上游和中台仍有模拟。
- 原 8 秒超时请求的服务端日志显示最终完成耗时 **23.150 秒**、8 条结果，不构成正常时延或 Top 20 通过。一次独立 US 出口纯 HTTP 首页对照在 **0.463 秒**收到头部、**0.516 秒**读完 93,179 字节，HTTP 200；用实际 OpenSERP HTML 解析器确认是 **soft_block**。因此不能以 HTTP 200 或低首包时间宣称搜索成功。
- 另加可选 `google_realtime=true` 上游候选补丁，缩短文档 load 等待并对渲染 DOM 批量解析，避免原逐元素路径和 feature 固定等待；保留原始 PAA 节点且不尝试解决验证码。独立缓存键避免混用两种采集范围。配套纯解析测试验证页偏移、摘要、最终 URL、PAA，以及验证码和结果共存时必须拒绝。`go test ./core ./google -run 'TestRealtimeSnapshot|TestSearchObservation|TestGoogleParseHTMLFixtures|Test.*Envelope|Test.*Cache' -count=1` 两包通过；补丁在仅应用 observed-url 的基线上可应用，产物逐文件比较一致。真实时延和完整模块仍待隔离现场验证，未替换生产二进制。
- 在同镜像、无对外端口、单独 1 CPU / 768 MiB / 192 PID 上限的临时容器验证候选，没有挂载生产数据库或凭据文件。默认镜像环境覆盖了配置文件的端口，首次探测只得到连接错误，修正为显式 CLI 参数后才进行搜索。原 `Page.HTML()` 快照版本单次观测为导航约 **3.412 秒**、快照阶段额外约 **10.188 秒**并最终超时；改为 CDP `DOM.getDocument` / `DOM.getOuterHTML` 后，一个独立请求导航 **3.271 秒**、快照解析完成 **3.668 秒**，返回 HTTP 403 软拦截，客户端共 **5.532 秒**。这些样本的上游状态不同，不能作为受控加速倍数或成功率证明。
- 另一个已验证 US 出口用不同查询独立探测，**2.352 秒**返回 HTTP 403 软拦截、零结果。没有对失败请求轮换出口重试，也没有拿后页替代首页。两次 DOM 候选观测均不是正常查询成功；第一次总耗时也超过 5 秒失败目标，故真实时延验收仍未通过。证据为 `/tmp/searchflow-aiapp124-{dom,second-us}-latency.json` 和 `/tmp/searchflow-aiapp124-dom-probe-server.log`。这些探针直接请求隔离 OpenSERP，不是完整网站／中台积分验收。
- 最终候选补丁新增参数解析、无效参数拒绝及缓存身份隔离测试。JSON 测试事件计 **45 项通过、0 失败、0 跳过**；最终补丁重新应用到 observed-url 基线后，6 个候选文件逐字节比较一致。新增预采入库前不得预留积分、退出先等待线程的回归后，Python 定向验证为 **109 passed、21 subtests passed**。候选 Linux 二进制已成功交叉构建，未上线。
- 最后一轮扩大回归为 **374 passed、131 subtests passed，0 failed、0 skipped，86.81 秒**，日志 `/tmp/searchflow-aiapp124-current-regression.log`。最终候选的无结果等待分支也改为 CDP 快照轮询，避免回到 JavaScript 元素查询；此等待分支没有真实正常结果验收证据。`git diff --check`、Compose middle profile 校验、最终补丁可应用及字节一致性检查均通过。临时远端探针容器已停止并移除；生产 OpenSERP 和实时运行器仍运行，启动时点分别为 `2026-11-22T09:39:35.525015849Z`、`2026-11-26T01:29:41.514101475Z`，本轮未重启。

## Autocomplete 与关键词 Trends：候选实现及来源验证

- 新增固定 Google Firefox 联想词协议适配器，先核验同一路由出口国家，再锁定 `q/gl/hl/client` 与最终主机；禁止重定向、环境代理、自动重试及超大响应。严格校验查询回显、建议列表、顺序、源响应摘要和出口证据；不是用相关搜索生成建议，也不宣称搜索量。
- 主 SERP 结果保存并发布后，运行器才异步采集联想词。新任务模块从 pending 开始，数据库原子领取防止重复；旧任务默认为 not_collected。已取消父任务不能启动源调用，服务启动时将遗留 running 标为传输未知，不自动重放。入库前模块完成或明确失败，`autocomplete_collection` 随上传 record 进入固定版本摘要；已返回的原 SERP 快照不被并发改写。
- 新增只读 `GET /v1/google/autocomplete?run_id=...` 和 Trends 的 `job_id/request_id` 读取模式，均保留鉴权与所属空间隔离。GET 不触发网络采集。原 Google 域 Trends 使用 term/geo 的同名路由保留，不被新接口截走。Trends 展示有源数据的 0–100 指数，缺数据点返回 null 并保留原始值；不跨时间窗口拼接，不冒充绝对搜索量。

真实来源样本（不是生产网站或中台完整验收）：

| 来源 | 条件及结果 | 证据 |
| --- | --- | --- |
| Autocomplete | 本地出口独立核验 SG，SG/en 一次调用连同首次国家核验 1.542 秒，10 条建议 | `/tmp/searchflow-aiapp124-autocomplete-live.json`；源响应 SHA-256 `76e44758c255feb8b5cd48a72a5d746655d1ca45335507e946b1e8a1c554eeb6` |
| Autocomplete | 原服务器直出先独立核验 US，US/en 单次 3.908 秒，10 条建议 | `/tmp/searchflow-aiapp124-autocomplete-us-live.json`；源响应 SHA-256 `f52736aa10f40e231ec41248431dfe296441eae000721047608076f29376feb4` |
| Trends | 复用关键词适配器，预热后 SG、today 3-m 单次 1.366 秒，93 个真实点 | `/tmp/searchflow-aiapp124-trends-series-live.json` |

上述 US 来源验证在原容器内仅执行内存脚本，没有写入生产代码或数据库，没有重启或发布；Autocomplete 成功不能替代普通 Google SERP 的 8 秒验收。

93 个真实 Trends 点另复用原始来源证据写入隔离临时 PostgreSQL，经真实回环 HTTP 分别按 job/request 读取，再导出 CSV 和 JSONL：两个入口结果一致，原始 source_fields、JSONL 序列及 CSV 全部 93 点逐字段深比较通过，has_data=false 的展示值仍为 null。没有再次请求外部 Trends；不是生产中台固定版本读回，也不把 93 个点算作 Google Search 千条质检记录。初次脚本未设置 DATABASE_URL 导致导入 Handler 时连接默认 5432 失败；补齐临时数据库变量后完整执行通过，没有改动产品连接默认值。

新增联想词、模块视图、实时 HTTP/数据库/运行器和原 Trends 的首轮定向验证为 72 passed、2 subtests passed（3.61 秒）。随后补出口不匹配与不支持地区不得发起源请求的用例。中间测试误以为通用参数会把小写地区规范成大写而失败；检查实际契约后保留既有严格地区枚举，没有扩大产品准入。

最终扩大回归覆盖新增适配器/视图、实时 SERP、旧 Google API、图片历史/退役、News、中台、产品、免费 Google、首页验收、重试、发现、Trends、代理池、快速请求及 console：**448 passed、134 subtests passed，0 failed、0 skipped，90.33 秒**。日志 `/tmp/searchflow-aiapp124-autocomplete-trends-regression.log`。外部上游与中台在回归中仍有模拟，未触发公司 CI。

**尚未通过**：上述新模块的生产发布与实际中台读回、共享 50 美元硬预算的全通道现场验收（下节为本地增量）、真实 Credits/缓存账单、正常美区 SERP 8 秒、验证码全链路 5 秒、完整 PAA/AIO/GEO 通道及千条质量验收。因此不能宣布 AIAPP-124 完成。

## 全搜索共享硬预算：本地第一阶段

新增 `realtime/search_budget.py`，以 PostgreSQL 单例策略行串行化全站费用准入，不按客户空间、Key、任务或来源分配独立的 50 美元额度。金额用精确十进制，币种固定 USD，上限不能配置成超过 50 美元；固定日成本也占用上限。该账本约束采集侧来源成本，不是用户 Credits，也不把批准上界当真实供应商账单。

### 约束与故障语义

- 每次可能访问搜索来源的完整 transport invocation，在调用前持久化获准费用上界。报价必须由受信操作员配置具体通道、供应商、有效期和审批引用；缺策略、缺报价、报价过期或熔断时，不发起来源请求。上界须覆盖该次调用的全部内部重试、代理和带宽费用，不能拿客户端默认参数或客户自报价格当报价。
- 不存在默认“免费”报价或绕过开关。固定成本为零、每次调用为零，也需要操作员的明确依据；本地 synthetic fixture 的零价不构成生产成本证据。报价/固定成本、来源合规准入和调用授权是三个不同问题，配置预算本身不授权采购或放开来源。
- 本地已存缓存读取不进入来源调用，不新预留来源费用。普通返回（包括错误 HTTP 响应）仍按上界占用当天预算；只有独立确认的账单才能降低占用，不因解析成功、验证码、403、超时或用户取消自动假定供应商免费。
- 进入后崩溃、连接未知及未确认结束的调用，将全额负债带入后续 UTC 日；不能靠进程重启或午夜清零释放。跨午夜才返回的调用也计入返回日。已经开始和结束的上界不是实际已扣款数。
- 报价更换不回写旧调用的冻结上界；策略更新不清空历史费用，当天固定成本只能保留更高已登记值。真实账单超过批准上界时，保存实际金额、提交全站熔断，再明确报错；不能让报错回滚掉真实账单或掩盖已经发生的超支。

### 已接入的调用路径

- 网站/客户实时和普通 Web、旧 Direct/Whale 使用的 `run_serp_campaign`；预算检查在真实 `GoogleTransport.fetch` 入口、外部 OpenSERP 请求之前。默认深采仍 11 页，不用减页规避成本。
- Google News RSS、Google News 解包 HTTP、Trends 热榜的每次真实 HTTP 尝试；代理失败后的下一次尝试重新过共享账本。关键词 Trends 将预热、Explore 和 multiline 视为完整 invocation 的获准上界，重试代理不能重置预算。
- Autocomplete 在来源前（包括出口预检前）过同一账本；主 SERP 已发布后模块预算不足，返回独立模块失败，不伪造建议或覆写主快照。
- 旧 crawler/coordinator、Google experiment、benchmark、Markdown 采集导出与 recovery 的已知搜索入口也绑定该账本。浏览器子进程受外层 transport invocation 上界覆盖，不重复计算成另一份客户额度。

**第一阶段覆盖限制**：该阶段尚未接入独立 `data_capability_*` 的付费候选执行器；后续本地接入见下节。尚未建立真实来源的 ChatGPT Search/Perplexity/GEO 仍需在各收费 hop 前接到同一账本并用真实账单回填，通道枚举不是已接通能力。底层协议适配器可供受信诊断脚本单独调用，不能将不带 guard 的适配器直接注册成生产采集通道。因此不能声明“所有来源的 50 美元硬顶已验收”。

### 本阶段验证

- 独立临时 PostgreSQL/schema 验证了不同来源、不同 owner、不同账本实例和独立连接共享同一 50 美元限额，12 个并发申请仅允许固定成本后剩余额度内的 5 次进入。覆盖缺配置/报价、过期、停用、禁止重放、重启/跨日未知负债、跨午夜返回、固定成本不得调低清零、精确账单幂等及超额真实账单保存后熔断。
- `run_serp_campaign` 的真实预采入口经本地数据库执行预算耗尽负例，未 mock 该运行器：Google transport 的底层 `_fetch` 零调用，中台 create/collector 零调用，任务明确失败 `search_daily_budget_exceeded`，用户 used/reserved 均零、Credits=0，预算账本没有创建实际来源调用记录。此场景在中台预留前拒绝，因此不是拿本地额度冒充远端退款。
- 缓存命中零预留，RSS 重试逐次申请，Autocomplete 拒绝发生在出口探测和建议请求之前。另用真实 PostgreSQL 行锁证明账本锁等待超过500毫秒时不放行 Google，账本查询有2秒 statement timeout；这是锁等待防护，不是整个实时搜索8秒验收。
- 初轮定向为194 passed、27 subtests。新增真实预采负例第一次错误地给内部执行器传了删掉队列字段的公开 job 视图；改用实际 `load_step_job` 后，连同冷进程 schema 测试24项通过。旧 Trends Mock 夹具显式补 `search_budget=None`，没有在生产逻辑里放宽预算检查。
- 最终扩大回归 **579 passed、138 subtests passed，0 failed、0 skipped，100.54秒**；覆盖预算、SERP/模块、新闻/图片历史、中台、产品、代理、快速请求、console、冷进程 schema/readonly 复用、旧采集及 experiment/recovery/Markdown 导出。日志 `/tmp/searchflow-aiapp124-shared-budget-final.log`。最后一处账本故障错误提示改为“在途费用保留”后，预算和真实预采定向另复验 **22 passed，6.24秒**，不重复加总测试数量。外部来源在测试中受控或模拟，没有触发公司CI。

### 生产前置与回滚

1. 冻结明确代码清单和生产 SHA。单独用 `SearchBudget(base).initialize()` 初始化新增 `sf_search_budget_*` 表，`base` 必须指向所有采集器共用的 PostgreSQL/schema；不能各机各建账本，也不要为了新预算执行工作树中的历史正文/hash 迁移。
2. 由受信操作员基于真实合同/成本证据配置 `configure(daily_limit=..., daily_fixed_cost=..., approval_ref=...)` 与各 `quote(channel, provider, maximum_cost=..., approval_ref=..., expires_at=...)`，逐一覆盖完整调用最坏费用并有有效期。未取得依据前不配置生产零价、不采购新通道。本地源码不包含供应商报价或生产策略。
3. 核验所有在用搜索运行器读到同一策略、并发最多 50 美元、失效/超额时来源未被调用，且无绕过账本的旧运行器。付款回执仅通过受信 `reconcile(..., actual_cost=..., billing_ref=...)` 对账；未知费用不清理。
4. 发布及回滚均先关闭新采集准入并处理在途任务。不能把回滚成旧无 guard 版本当成预算恢复，也不能删账本、改日期或把未知费用归零。历史读取和下载继续可用。

本阶段未修改生产数据库、价格配置或运行器，未恢复自动采集、正文、旧 Whale 上传/领取，也未触发新搜索或付费来源调用。

### 工作树限制

开始时 `main` 已有大量未提交修改和未跟踪源码，并落后已知远端 9 个提交。本轮未重置、拉取覆盖、提交、推送或创建分支。后续上线必须冻结明确文件清单及摘要，备份线上文件并核对实际版本；不得部署整个工作树覆盖历史功能，也不得以本地测试结果声称公司 CI 已通过。

## 付费候选通道接入共享预算：本地第二阶段（2026-11-28）

`CapabilityExecutor` 将四个已有候选能力映射到同一 `sf_search_budget_*` 账本：SerpAPI Trends → `google_trends`、AI Mode → `google_ai_mode`、AIO → `google_aio`，Google Ads 关键词量 → `google_keyword_volume`。本阶段没有创建或采购新的真实来源，没有配置生产报价。

### 许可、调用与账单的不变量

- 每个收费 hop 在有效来源许可、任务租约、取消状态、来源间隔及任务剩余预算检查后，再通过全站预算。adapter 给出的每跳上界不能大于操作员获准报价，币种必须是 USD；不按汇率猜测费用。
- 全站占额与 `sf_capability_dispatches.call_attempts[].search_budget_call_id` 在同一个 PostgreSQL 事务内提交，事务失败两者一起回滚。来源回调只在这两份 journal 都已经对独立连接可见后进入，避免只有一份账本已经提交却实际继续调用。
- 下一 hop 会核对既有 global owner、provider、channel、上界和真实账单与本地 receipt 一致。缺关联的旧记录返回 `search_budget_legacy_unreconciled`，不能借恢复、重试或不同 account scope 重新得到一份全站额度；旧费用须独立核账。
- 真实账单先独立提交至全站账本，再保存 capability receipt。即使本地 receipt 事务提交失败，已经确认的全站实际成本仍保留；晚到相同账单可幂等补齐本地 receipt，不重新请求来源。未知账单保留原上界，不因本地失败、取消、零用户 Credits 或新 UTC 日自动释放。
- 真实账单超过获准上界时先保存实际金额、提交全站熔断，再保存任务已知费用。已发生超支不能被“拒绝下一 hop”抹去，也不能承诺能事后撤销供应商费用。

### 单次 SerpAPI 漏口修复

新增原生绑定验收直接检查四个 adapter 的实际全站收费记录，发现旧 SerpAPI Trends/AI Mode 在未配置重试时直接走 `_once`，根本不调用执行器 `before_call/confirm_bill`，因此仅修改执行器不能覆盖该路径。新增验收首先真实失败：预期有一条全站收费记录，实际为零。

修复后执行器下的单次调用也必须先准入 `query` phase 并保存真实 receipt；缺明确每跳上界时在来源前拒绝，原生 route 同时拒绝缺上界配置。单次响应仍使用原 `response.save` 结构，避免为了接账本把既有 `/response` 返回改成重试多调用封装。无 raw 存储许可的单次路径仍可仅保存允许的派生事实与费用，不为预算强行开启原文保留。

原生 AIO 的 search/expand 和所有显式重试仍逐 hop 过账。其他 Web 通道先占用余额后，AIO 可保留已经采到的 inline answer 并标 partial，而不是在没钱展开时重新发起搜索、丢掉首账单或伪装引用完整。可信诊断代码直接调用低层协议适配器不等于生产执行器准入；此实现不是任意 Python 代码的网络沙箱。

### 验证记录与限制

新增独立 schema 用例覆盖跨来源首 hop 拒绝、下一 hop 拒绝、两份 journal 提交可见性、事务回滚、未知调用不重放、晚到账单幂等、全站账单提交后本地提交失败、超额熔断、币种拒绝、旧关联拒绝，以及跨租户/不同 account scope 并发争用剩余额度。原生 adapter 验收额外检查 Web 占额后 Trends/AI Mode 重试与 AIO 展开均被拒绝，且保留此前已经确认的账单。

中间扩大回归暴露旧重试测试在同一 subtest 循环里先制造超额账单、再运行普通场景，因此新全站熔断正确阻止后续调用；已将超额场景拆成独立用例，同时明确断言全站 disabled 和真实收费已保存，没有重置生产逻辑来满足旧测试。

另一项已复现的非本阶段失败是 `tests/test_data_capability_ui.py::test_workspace_keeps_data_flows_and_retires_obsolete_feature_controls`：既有断言要求页面同时包含 `$SEARCHFLOW_ACCESS_KEY` 与 `$SEARCHFLOW_API_KEY`，当前工作树页面不满足。它与本阶段预算修改不相交，本轮没有修改 UI 或改写该断言；后续定向扩大验证明确 deselect 这一项，不把它当通过，也不把所选通过宣称全仓全绿。

本地 synthetic 费用、SerpAPI/Ads 形状和真实 PostgreSQL/回环 HTTP 只证明代码路径，不证明供应商许可、真实采购价格、真实付费调用、用户 Credits、共享账本生产恢复或全搜索日硬顶已现场验收。发布前必须独立核对旧 invoice 与全站账本，所有运行器连接同一数据库/schema，且没有旧无 guard 运行器；缺报价继续安全拒绝，不能以生产零价配置绕过。

### 本阶段最终验证

最新代码一次扩大回归 **652 passed、564 subtests passed、0 failed、0 skipped、1 deselected，122.54 秒**。执行命令：

```sh
TEST_DATABASE_URL=postgresql://127.0.0.1:55474/postgres \
DATABASE_URL=postgresql://127.0.0.1:55474/postgres \
.venv/bin/python -m pytest -q \
  tests/test_search_budget*.py tests/test_data_capability*.py \
  tests/test_google_serp*.py tests/test_google_search_module_views.py \
  tests/test_google_autocomplete.py tests/test_middle_live_runtime.py \
  tests/test_middle_ingest.py tests/test_product.py tests/test_web_live_retry.py \
  tests/test_google_live_acceptance.py tests/test_discovery.py \
  tests/test_keyword_trends.py tests/test_proxy_pool.py tests/test_quick_request.py \
  tests/test_free_google.py \
  --deselect=tests/test_data_capability_ui.py::test_workspace_keeps_data_flows_and_retires_obsolete_feature_controls
```

日志 `/tmp/searchflow-aiapp124-paid-google-final.log`，核心代码与新增账本验收文件的 SHA-256 清单 `/tmp/searchflow-aiapp124-paid-budget-files.sha256`。deselect 项是上文已复现的界面断言失败，不是缺环境跳过；同文件其他测试照常执行。这不是全部测试文件的全仓通过，也不是公司 CI 或生产验收。单次路径的无 raw 保留与缺上界拒绝均在本次命令实际执行；Ads 保留共享预算错误码，而不统一掩盖为来源授权失败。

本阶段没有生产发布、生产策略/报价写入、供应商调用或采购，没有恢复自动采集、正文或旧 Whale 开关。正常 US/en 8 秒、首页验证码全链路 5 秒/真实零 Credits、24h 热缓存的真实 5/1 Credits、完整 PAA/AIO/GEO 真实来源及千条 `validation_raw` 仍未验收，整个 AIAPP-124 继续保持未完成。

## 24h 热缓存与中台计费：现场契约复核（2026-11-28）

本阶段先检查现有路径能否正确承载缓存的真实 1 Credit 结算，没有先创建另一套本地 Credits 钱包，也没有把不同请求的幂等复用冒充收费缓存：

- 当前 `SerpQueries.submit` 只有按空间和幂等键复用；不同幂等键会新建 job。下层 discovery 缓存按 query/locale/page 使用，私有来源默认仅原 campaign 可复用，不能据此声明跨任务 24h 热缓存已经交付。
- `ProductStore.finish` 的 `charged=0/1` 是本地搜索用量，不是中台 Credits。当前 SERP 响应将中台账单未知值保留为 `credits_charged=null`；没有把本地成功的 1 单位用量改名为缓存 1 Credit。
- 工程规格 `DC-V1-T06` 提到内部钱包与 `reserve/settle/release`，但这些是需要落实的接口要求，不等同本项目已有可用凭据或已确认请求/回执契约。仅凭工程规格不能自行构造线上扣费请求。

### 本次只读现场结果

使用生产容器现有 Consumer 凭据，仅通过正式 HTTPS 发起读取，凭据未导出、未打印。未新建搜索、live query、任务或积分预留：

| 检查 | 结果 | 可以与不可以推导的结论 |
| --- | --- | --- |
| `GET /openapi.json` | 404 | 该地址不是可用正式契约入口；后续按已有部署文档改查 `/openapi.yaml`，没有将 404 当作整个服务不可用。 |
| `GET /openapi.yaml` | 未带凭据及现有 Consumer Bearer 均为 401 | 当前读取方式拿不到正式契约；不能据此认定钱包/缓存接口不存在，也不能擅自换用管理员或其他账户凭据。 |
| `GET /v1/live-queries/lq_1bfa7047567d7c5762036fc218576c6d` | `2026-11-28T13:37:37.353297+00:00` 读取 200，`status=succeeded` | 现有 Consumer 的历史查询读取仍有效，401 不能笼统归咎为 Consumer 凭据失效。 |

该历史 GET 实际返回顶层 `live_query/runs`。`live_query` 字段为 `api_key_id/consumer_id/created_at/deadline_at/id/max_items/query/resource_kind/status/updated_at`；唯一 run 的字段为 `collection_task_id/created_at/id/live_query_id/result/source_platform/status/task_status/updated_at`，其中 `source_platform=google_search`、`status=succeeded`。两层均没有返回 `dataset_id` 或 Credits/缓存计费字段，而运行器配置的数据集是 `social_media_raw`。

这是一个已完成历史请求的响应形状，不证明新建请求、其他接口或平台内部账本也没有这些字段。它还暴露了候选客户端的上线兼容风险：当前 `MiddlePlatformClient._live` 要求响应中有匹配的 `dataset_id`，不能未经正式替代范围证明就删掉这一校验、把配置值补进响应或假称范围已验证。需要中台维护方明确实际可读契约与查询/任务/数据集绑定方式，再接入缓存收费与回执。

随后将同一历史 GET 的真实响应保存在本机权限 600 的 `/tmp/searchflow-aiapp124-middle-history-contract.json`，SHA-256 `96e6aa5b0e34b3d1648708c6cca5c2cdc9eb26840e4ccd96135f19864d6e7c8a`。使用当前工作树的 `MiddlePlatformClient._live` 离线回放，固定 expected ID 与配置数据集 `social_media_raw`，实际返回 `middle_invalid_response`；原始历史状态仍为 succeeded，响应确实缺 `dataset_id`。回放没有请求来源、没有建立任务，也没有将临时占位凭据用于网络。该结果证明当前候选客户端不能直接接受此现网历史形状，不能外推成已部署网站全部故障；未修改校验来掩盖差异。

`2026-11-28T13:45:45.073775+00:00` 再次使用相同现有 Consumer 做有界只读复核：正式 `/openapi.yaml` 仍为 401；同一历史查询仍为 200/succeeded，query/run 字段集合未变，仍无数据集及缓存/积分回执字段。三个连续目标轮次内该契约依赖未解除，也未收到所需仓库、正式契约或受信集成入口。已将目标标记为 blocked，保留全部未完成验收项；不将停止无效重试写成完成，不增加模拟测试或新搜索来替代外部前置条件。

因此本阶段没有实现“命中缓存就直接本地收 1 Credit”、没有配置默认免费报价，也没有上线绕过中台的缓存交付。继续推进真实缓存和账单，需要中台正式契约读取入口或维护仓库，以及受信钱包/缓存回执的集成方式；不可通过共享其他租户的私有结果、刷新缓存时间或伪造积分回执消除该依赖。现有正常搜索、PAA/AIO/GEO 真实通道和千条质检的未完成状态不变。

## Google 图片退役：本地实现（2026-11-28）

新图片请求与已有历史必须区分，不能只隐藏页面选项就宣称退役：

- 客户单条、混合批次、网站快速请求、手动任务、持续来源设置、通用 campaign 创建和旧 Whale campaign 恢复均拒绝新图片采集。客户接口返回 `410 google_images_retired`；旧 `SEARCHFLOW_MIDDLE_IMAGES_ENABLED=true` 不能重新打开。拒绝发生在客户额度和平台请求预算预留之前。
- 旧活动图片 campaign 在 worker 创建 discovery 前停止；客户和管理端恢复、通用 `set_status(active)` 也拒绝。底层图片模块只保留历史字段适配，实际采集入口无网络实现，不能通过直接调用绕开上层门禁。
- Web 中台注册及 claim 只声明 `identity/title/body`，不再借图片来源声明 `assets/condition:other`。旧图片租约即使已保存消息、等待重试或上传，也按 `google_images_retired`、`retry=false` 上报失败，不再搜索或上传；延迟任务不必等旧重试时间才清理。
- 已绑定中台的旧图片 job 必须先取得明确中台终态再在本地结束；取消传输未知或仍 collecting 时保留原绑定，不能误报退款。中台早已成功的历史终态单独保存在 `retirement_middle_status`，不冒充 canceled 或零 Credits。完全未请求中台的任务才记录 `credit_reservation=not_requested`。
- 历史图片字段适配、公共／私有记录、客户成功任务、CSV／JSONL、固定版本校验保留。API 新建来源枚举与接入指南移除图片采集声明；历史来源筛选仍支持 `google_images`。

新增真实隔离 PostgreSQL 验收包含：退役请求零任务／零额度／零平台预算预留、旧图片 campaign 不可恢复、已保存上传消息的延迟租约直接终结，以及历史客户图片记录导出与跨空间拒绝。固定版本远端响应、取消回执及新搜索仍有 mock，不构成真实中台退款或生产退役证明。

中间扩大回归发现用 `object.__new__` 建立的旧 Web 测试夹具没有初始化运行器来源／平台；已修复夹具，没有为此放宽生产校验。第一轮为 424 passed、134 subtests、1 failed；修复后的扩大回归为 426 passed、134 subtests、0 failed、0 skipped（90.53 秒）。随后补充中台已成功终态的退役记录分支，最终复验结果另记。

最终代码扩大回归：**437 passed、134 subtests passed、0 failed、12 skipped，91.02 秒**，日志 `/tmp/searchflow-aiapp124-image-retirement-verified.log`。范围包括实时 SERP、地区、图片及历史、News 解包、Trends、中台、客户产品、快速请求、代理池、console、campaign 冷启动 schema 和队列单测。12 个跳过全部属于缺少 `TEST_REDIS_URL` 的真实 Redis 集成用例，不把它们当通过。

随后创建仅监听 `127.0.0.1:56389`、禁用 RDB／AOF 的临时 Redis，设置 `TEST_REDIS_URL=redis://127.0.0.1:56389/0` 单独执行 `tests/test_campaign_queue_integration.py`：**12 passed、0 failed、0 skipped，0.74 秒**。代码未再改动；因此本次所选范围共有 449 个不同主测试和 134 个子测试实际执行通过。这不是全部 187 个测试文件的全仓回归，不是公司 CI，更不是生产时延／Credits 验收。

阶段结束已核对临时 Redis 的 PID 后关闭，并确认回环端口拒绝连接；临时 PostgreSQL 也已正常停止，`127.0.0.1:55474` 返回 no response。`git diff --check`、Compose middle profile 校验退出 0。未触发公司 CI。

### 图片退役的生产出口，尚未执行

1. 冻结本次文件及摘要，备份线上版本；清点客户图片 job、活动／暂停 campaign 和 Direct 图片租约，只读检查中台绑定与账单。
2. 配套发布 API 准入、worker、Web 中台运行器和实际网站的新建入口；不能只换页面，不能单独上线某层而留下旧恢复路径。普通 Web 深采默认 11 页不变。
3. 按绑定取得终态回执，核验旧图片任务不再采集／上传、历史下载仍可用。对取消未知保留绑定和告警，不能手工清除记录冒充已退费。
4. 核验生产新建图片请求的 410、零预留和用户历史权限；确认没有仍宣称图片能力的旧采集进程。Google Search Key 与 Web 共享时不能直接吊销整个 Key，避免误伤正常网页搜索。

本轮没有发布，没有修改线上任务／Key 权限，也没有开启自动采集、正文或旧 Whale 开关。图片现场出口和整个 AIAPP-124 都仍未通过，不能据本地图片回归关闭任务。

### 图片生产只读基线

`2026-11-28T12:22:12.272578+00:00` 在原 `searchflow-middle-live-1` 内，直接以 `REPEATABLE READ, READ ONLY` 事务查询现有数据库，没有初始化 schema 或修改任务：

| 范围 | 观察到的状态计数 |
| --- | --- |
| 客户 `google_images` job | succeeded 7；无 queued／running |
| 包含图片来源的 campaign | completed 436、failed 476、paused 70、stopped 17；无 active |
| Direct 图片条件租约 | failed 25、lease_lost 7、succeeded 47；无 running |

这说明当时没有图片在途任务可供实际取消验收，但仍有 70 个暂停 campaign 需要禁止恢复，7 个成功客户 job 需要保留读取。没有删除或修改这些历史记录；`lease_lost` 不冒充中台失败回执。此快照不证明来源 Key 已退役，也不能代替新请求的线上 410 验收。

首次查询发现开关不在所猜测的独立列内，没有据缺列推断开关状态。随后按实际 schema 在 `2026-11-28T12:23:31.979789+00:00` 只读复核：`serp_collector_settings.runtime_config.continuous_enabled=false`、`content_fetch_enabled=false`；`whale_serp_settings.uploads_enabled=false`、`claims_enabled=false`。本轮没有更改这些值。

## 千条质量门禁：本地候选（2026-11-28，继续）

新增 `realtime/google_validation_quality.py` 与只读命令 `scripts/google_validation_quality.py`，复用原 `link_message` 消息、终态回执及 `WhaleReadbackClient`。使用说明及输入契约见 `docs/google-validation-quality.md`。本阶段推进的是实际验收工具，不是再造采集器、钱包或通过文档替代质量验收。

- 客户端新增显式 `read_pinned_many(include_body=True)`，保留原默认无正文读取和既有调用行为。每项先校验数据集/来源/固定版本/hash，再交给质量工具；缺少正文不会从 platform payload 快照或当前 document 补造。正文路径必须来自正式响应契约，当前没有猜测线上字段。
- 门禁检查至少 1,000 个窗口内真实非缓存唯一观察、空正文 `<1%`、重复 `<3%`、未来时间 0、三字段完整率 `≥98%`，以及来源标准正文与固定版本实际正文的一致性。重复身份不采用全局 URL；不同真实查询可合法出现同 URL。合成、历史或缓存行不能由测试通过转为真实新采证据。
- 完整 Top20 样本按中台 query/task 汇总，两页保留独立 request 身份；完整覆盖与排名冲突另列。格式错误不从分母删除，未回读不记空正文 0%。输出不含原始数据或凭据；来源真实性及 staging 备案仍需独立复核，工具不会自动授予生产准入。

第一轮定向验证 36 passed、48 subtests；补充跨页身份、严格比例边界、冲突排名及 CLI 负例后，扩大范围为 **88 passed、69 subtests passed、0 failed、0 skipped（2.04 秒）**。范围为 `test_google_validation_quality.py`、`test_google_whale_readback.py`、`test_google_whale_readback_probe.py`、`test_google_live_acceptance.py`、`test_google_serp_features.py`、`test_google_serp_domains.py`、`test_middle_ingest.py`。这些是本地合成 oracle 与 mock Consumer 检验，不是实际千条质检，不是全仓或公司 CI；最终记录见后续验证。

没有新增真实搜索、上传、生产发布、付费来源调用或线上开关修改。实际千条 GEN-14、正常美区搜索 8 秒、验证码 5 秒/零真实 Credits、24h 热缓存及 GEO/PAA/AIO 正式通道的现场验收仍未关闭。中台正式范围/缓存/积分契约或维护仓库，以及 staging 新采许可和实际版本正文读取契约，仍是完成全目标的必要外部输入。

本阶段最终验证：**89 passed、71 subtests passed、0 failed、0 skipped（2.28 秒）**，范围同上；日志 `/tmp/searchflow-aiapp124-validation-quality-final.log`。新增 oracle 同时验证合法 9/1,000 空正文可以通过，而 10/1,000 必须失败；源正文缺失与固定版本的显式空文本按同一空值语义比较，不为了逐字相等伪造源文本。`git diff --check` 与三个候选 Python 模块的 `compileall` 均退出 0；文件摘要保存在 `/tmp/searchflow-aiapp124-validation-quality-files.sha256`。未触发公司 CI，无本次公司流水线报告。

## 用户授权更新部署后的进展（2026-11-28）

已基于正式代码发布三个模块的独立图片准入安全补丁，并部署隔离质量工具；新图片客户 API/网站请求实际 410，历史 5 条 CSV/JSONL 深比较通过，原请求数 74,533 和开关保持不变。正式 Web/PRD 已重启，其他采集运行器未切换。整包因缺预算策略和正式中台范围/钱包/正文读取契约没有硬切上线。

两轮全仓自测未全通过；修复本轮相关问题后，最终相关回归 129 passed、72 subtests，剩余 17 个缺历史冻结包的测试及 1 个既有 UI 断言仍失败。详细发布清单、真实接口证据、测试数字、未通过项和回退步骤见 `docs/google-aiapp124-deployment-2026-11-28.md`。这仍不是 AIAPP-124 完成证明。

## 代理恢复后的真实搜索与链接解析优化（2026-11-30）

- **原异步入口恢复实际交付。** 现有站点测试空间通过公网 `/v1/search` 提交 1 笔 US/en、`max_items=20` 的真实请求。HTTP `202` 受理耗时 0.071 秒，生产数据库的排队耗时为 4.940 秒，首个页面在提交后 50.379 秒保存。295.690 秒完成，20 条结果与 20 个中台固定版本通过载荷读回核验，公网数据接口返回 200；站点结算 1 次、预留为 0。11 页尝试中第 2 页等 3 页返回验证码、另 2 页返回 403。这 20 条来自原深采任务，包含后续页，实时 US/en 和前两页 Top20 仍待独立验收。对本次新入库的一条固定版本执行独立正文读取，HTTP 仍为 403。
- **已定位首页两个耗时段。** 同一上游请求的 OpenSERP 日志记录 19.675 秒，客户端整页采集耗时 42.570 秒，相差约 22.9 秒。首页 9 条自然结果均为跳转链接，7 条解析成功。已在本地实时版将独立链接改为最多 3 个同时解析，重复跳转只处理一次，使用各自会话与原搜索出口。各链接共用页面时间预算，结果仍按原始排名保存。普通深采继续使用串行解析及原有预算。
- **验证范围。** 定向回归 132 项和 34 个子测试通过，隔离 PostgreSQL 的扩大回归 154 项和 34 个子测试通过。受控模拟中，9 个链接各设 0.12 秒延迟，4 组重复的耗时中位数由 1.1223 秒降至 0.3831 秒，结果链接和位置一致。生产未部署本次候选。下一步应测真实实时版的 OpenSERP 首屏耗时，因为本次 OpenSERP 单独已超过 8 秒。最后生产复核时在途为 0，持续采集、出版社正文与旧 Whale 开关继续关闭，深采配置为 11 页。

证据目录为 `output/aiapp124-latency-20261130/`。`public-sample.jsonl` 记录公网请求，`final-production.json` 记录过程复算和新固定版本正文权限，`openserp-first-page.log` 记录同一首页的上游耗时，`controlled-redirect-timing.json` 与 `realtime-integration.log` 记录本地验证。

## OpenSERP 首屏对照与浏览器快照修复（2026-11-30）

- 同一 Chromium、同一隔离页面包含 10 条自然结果和一个延迟 12 秒的图片。交替执行普通分支与实时分支，两边逐条比较 URL、标题、摘要和排名。加入相对 `/goto` 链接后，实时分支首次返回错误路径。修复后按实测最终页面 URL 转为绝对地址，保留原跳转参数。最终候选两次分别为 0.6120 和 0.6240 秒，普通分支分别为 9.5288 和 9.4096 秒，10 条逐项一致。
- 在采集机隔离运行候选。共享库存有 53 条，地区预检核验了其中 30 条并找到 1 条美国出口。预检仅访问地区核验服务。随后在这条线路上两次独立发送同一 US/en 首页请求，分别在 6.5821 和 4.7735 秒返回 502，均为 0 条。第二次保留的协议错误显示 Chromium 在读取 HTML 时找不到已取得的节点 ID。
- 仅将已观测的失效节点错误交给同一页面的快照重取流程。隔离候选复测成功识别 Google 拦截，OpenSERP 在 5.1291 秒返回 403 `blocked`，0 条结果。该次未请求第 2 页，之后停止真实来源探测。这个样本没有通过 8 秒正常结果验收。
- 该次还发现 Rod 的 `Page.Info()` 沿用浏览器上下文，可能使快照阶段超出自己的预算。最终候选改用绑定到该页面及其期限的 `Target.getTargetInfo`。读取最终 URL、首次及后续快照、轮询等待共用 2 秒 I/O 预算，超过预算返回搜索超时。其他浏览器错误及 CAPTCHA 检测沿用原处理。缺结果的本地 Chromium 场景在 2.1531 秒返回搜索超时。最终 Go 定向回归 47 项通过，Linux 二进制构建通过。Python 数据库与接口定向回归 149 项、23 个子测试通过。
- 候选未部署，隔离容器已移除。生产前后各有 74,544 条 SERP 请求，网站、直连中台任务和分页租约在途均为 0，深采启动和生产生效配置均为 11 页。持续采集、出版社正文及旧 Whale 开关关闭。证据见 `output/aiapp124-speed-20261130/` 的 `verified-us-source-diagnosis.log`、`bounded-source.log`、`contextual-browser-fixture.log`、`go-regressions-contextual.jsonl`、`python-regressions-final.log` 及 `production-final.json`。

## Google Web 跳转并行解析发布（2026-11-30）

- 基于正式冻结版本只替换 `free_google.py`。有采集截止时间、且使用现有代理的 Google Web 请求，共享原截止时间，每页最多同时解析 3 个不同跳转。同一个跳转只解析一次，按原自然结果顺序交付。跳转仍使用搜索时的代理、现有目标 URL 校验和原等待协议。没有代理或没有采集截止时间的正式路径仍串行。
- 同一正式镜像、禁用容器网络的对照中，模拟每个跳转等待 120 毫秒。4 次重复的耗时中位数从 1.1520 秒降到 0.4806 秒，9 条结果链接和名次逐条相同。正式镜像发布前候选与安装后各通过 5 项定向测试。当前工作树另有 145 项测试和 37 个子测试通过，覆盖实时入口、地区校验、首页失败处理、持久化和单文件回退。
- 仅重启 `searchflow-middle-live-1`，回退预检和站点健康检查通过。正式文件 SHA-256 为 `5a439077ecb252da934202a15b7808bfe637471de764beaa154137f805ac8150`。备份位于采集机 `state/aiapp124-wrapper-release-20261130/release/backup/`。发布前后 74,544 条请求、额度和开关一致，三个在途计数均为 0，深采 11 页，其他 8 个服务未重启。
- 本轮没有新发起 Google 查询。真实 US/en 样本仍停在上一轮 403，OpenSERP 浏览器候选与同步实时 API 仍待真实结果验收。发布跳转优化时，正式运行器仍每 5 秒查询空闲队列，与先前样本的 4.940 秒排队一致。证据见 `output/aiapp124-wrapper-release-20261130/`。

## Google Web 提交后唤醒运行器（2026-11-30）

- 新的 Google Web 中台任务与 PostgreSQL 唤醒通知同一事务提交。回滚、幂等重放和其他来源不发送通知。通知只带固定字符串，无查询、账户、任务 ID 或凭据。运行器在查询持久化队列前建立监听，保留原单运行器锁、队列归属、额度和轮询间隔。通知漏掉时继续扫描持久化队列。
- 在采集机用相同正式镜像、独立 PostgreSQL 17 和实际提交方法及队列循环对照。旧版 5.054491 秒，最终候选 0.306988 秒进入运行器处理，首轮并行本地对照因两组抢同一数据库的 advisory lock 失效，改为串行后通过。正式镜像候选 4 项通过。最终工作树 156 项、39 个子测试通过。
- 仅更新正式运行器的 `middle_live_runtime.py` 和 Web/PRD 共用的 `product.py`，重启这三个服务。首次发布预检因正式 API 目录权限停在写入前，随后使用已有 `sudo -n` 权限逐文件安装，保留属主及模式。两个发布目录内均有原文件备份和校验回执，两个回退预检通过。生产运行器确认收到通知，探针自身在 0.121699 秒收到数据库回执，未创建任务或搜索。健康检查通过，其他 8 个服务启动时点未变。前后 SERP 请求均为 74,544，额度一致，三个在途计数均为 0，深采 11 页。证据见 `output/aiapp124-queue-wakeup-20261130/`。
- 以上数字仅覆盖排队与数据库唤醒。当前仍缺正常成功的 US/en Top 20 样本，8 秒同步交付未验收。

## 端到端验收依赖复核（2026-11-30 UTC 03:41 起）

- 直接检查当前正式 PRD 进程：`google_serp_http` 模块不存在，Google 命名空间也未分发到实时候选；生产库没有 `sf_google_realtime_serp_runs`。因此当前公开快速请求仍是既有异步链路，不能把受理 202 或排队优化当作同步实时入口已上线。
- Web、PRD 和运行器此前均未配置 Serper、SerpAPI 或 DataForSEO 的环境凭据；本轮再次核验 PRD 和运行器，相关环境项仍为空。这不证明服务器其他位置绝无凭据，也没有搜索或复制其他未授权凭据。正式数据库没有候选所需的搜索费用策略/报价表，直接发布当前候选会因缺费用准入而拒绝来源调用；不配置虚假零价来绕过。
- 当前私有库存 53 条均 fresh，但库存可用不证明 US/en 搜索正常。最后一次已验证美区出口的真实首页结果仍为 403、0 条，本轮没有再次触发搜索或更换出口重试。需要来源维护方恢复当前获准来源，或明确配置另一条获准来源及其费用授权，才能继续正常请求验收。固定版本正文 403 是另外的中台读取问题，不将其等同于搜索来源 403。
- 当前两个正式后端健康均为 200；请求 74,544、used=451/reserved=0、三个在途计数为 0、深采生效及启动均为 11 页，所有旧开关仍关闭。一次从 PRD 容器内探测 8096 得到 404，未将其视为健康故障，随后从主机正式 18093/18096 的 `/healthz` 核验得到 200。本轮无发布、迁移、来源请求或公司 CI。原始证据位于 `output/aiapp124-acceptance-audit-20261130/`。
