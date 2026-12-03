# 采集器复用整改与当前验收

2026-12-03，新加坡时间。本文件保留本轮架构和逐次试验记录。最新正式发布与验收以 [Google 采集整改与验收](marsyoo-collector-repair-2026-12-03.md) 为准。以下 r4、r19 和合并候选状态属于各次试验时点；不得用历史状态覆盖后续正式部署结论。历史监测文档中的新建独立监测运行器操作步骤不再作为目标方案。

## 结论

关键词监测已接入原 Google Web 采集器并原位部署，正式周期验收仍未通过。首个正式任务在第 11 页再次收到验证码，两次请求之间执行了冷却。第二个正式周期派发的 `OpenAI` 任务在第 3、6、8、9 页冷却后恢复，并采全 11 页。Marsyoo 于 15:02 新加坡时间记录 `google_search_publication_unknown`，没有文档或水位。两条正式任务都只配置了一次中台尝试。

四来源候选 r19 已在原验证身份运行，仅允许 `keyword_search / validation_raw`。Google News 复用原 RSS 和调度，通过日期窗验证，连续三轮自动执行各新增 2 条，水位衔接和 6 条固定版本读回均通过。Google Trends 当前热榜只提供快照，严格时间窗的完整性仍未确认。Web 历史两轮采全 11 页、各有 1 条入库回执，因目标地址或发布时间无法核验而失败，无水位。r19 补齐已有跳转等待逻辑，真实复测在首页收到验证码后停止。Maps 评论已有真实数据的两轮调度、合计 3 条入库和固定版本读回证据。r16 支持 `options`，验证应用创建 Maps 客户订阅仍返回 403。平台客户订阅路由指向 `google_maps_raw`，验证应用和采集器只允许 `validation_raw`。客户订阅路径、更大范围评论来源覆盖、商家新增／变更语义和正式身份切换仍待验收。

## Web、News、Trends 合并候选与监测交接

原 Web 运行器增加可选的 News 和 Trends 分发。仍只注册原 Collector ID，三来源分别复用既有实时、监测分发和 Consumer 读回。直领任务保留各来源和数据集过滤，轮流检查来源。启动先获取所有来源已有的 PostgreSQL 服务互斥锁。旧来源仍在线时，候选进程会在注册前退出。多来源注册先用 `/v1/collectors/me` 检查同一身份与显式平台、数据集、任务权限。

后台确认可以编辑既有 Key 的范围，不需要生成新 Key 或新 Agent。本轮生产权限未改。候选的私密清单项对应原 Consumer Key 文件及 `source_name`。由 `SEARCHFLOW_MIDDLE_ADDITIONAL_SOURCES_FILE` 指定，继续使用服务端凭据。现有三个实时容器的环境 Agent 名与 Key 实际绑定 ID 有历史差异，启用合并时应把 `WHALE_AGENT_ID` 设为原 Web Key 的真实绑定 `collector-google_search-prod-c0fc2624`。

生产 News 的 SQLite 有 9 个成功任务，其中 3 个带续采游标，分别保留 12、13、85 条待续结果。Trends 7 个成功任务中没有续采游标。`scripts/migrate_keyword_checkpoints.py` 已用正式只读 journal 和 PostgreSQL 预演，确认这 3 条可导入，写入 0 条。停机交接前必须排空旧 runner，并核对两个历史 `released` 任务在中台已终结。正式导入在同一数据库事务内保留原完成状态、去重集合和候选数据，遇到已有冲突即回滚，不转移在途租约。

合并候选 r3 相对生产 r4 调整 `middle_live_runtime.py`、`middle_ingest.py`、`middle_direct.py`、`middle_keyword_runtime.py`。多来源在同一原任务循环领取与续租。Web 冷却时 News、Trends 可继续执行，监测 Key 不领取实时任务。生产切换还要验证原身份权限、原实时负载、断点迁移及两个旧监测通道的回退。Maps 后台数据集标为“Google Maps 查询快照”。关键词监测按发布时间窗口工作，现有商家快照只记录观察时间，真实评论样本也未获得完整覆盖。本次候选未声明 Maps。

### 现网验证环境实测

11:23 新加坡时间，验证容器 `searchflow-original-multisource-validation-20261203` 启用候选 r3，沿用 `collector-google_search-prod-be831050`。权限仅覆盖 Web、News、Trends 的 `keyword_search / validation_raw`。原验证容器已停止，从它的 SQLite 向隔离 PostgreSQL 交接同一条活动 Web 任务。交接前后的任务状态一致，原身份、前 2 页和 `retry_at` 一致。正式运行器、正式权限及客户任务没有切换。

- Web 测试任务 `ctask_b86113074a20433c5fdb08897f7c7b43` 于 11:30 冷却结束后从第 3 页恢复。11:35 确认前 9 页共 78 次结果出现，第 10 页出现验证码，冷却截止 12:04:33。该时点无入库回执和已提交水位。
- News 手动任务 `ctask_3bed6b3c64bd2befeef0c68e1785918a`、`ctask_dc4a22b03446423ad41a58aec63ab0b8` 分别为 3 抓取／3 入库／0 重复，两批文档 ID 不重叠。时间均为 UTC，首轮窗口 `[2026-12-02T00:00:00Z, 2026-12-03T03:15:00Z)`，水位 `2026-12-02T07:59:57Z`。次轮窗口 `[2026-12-02T07:58:57Z, 2026-12-03T03:29:00Z)`，使用首轮返回的游标。两个任务的 `schedule_id` 均为空。周期计划 `csched_sf_unified_news_validation_20261203` 显示暂停，未派发本计划的任务。
- News 6 个文档均能从后台列出指定版本，读取正文返回 HTTP 502，其中上游返回 S3 `GetObject` HTTP 500。示例 `doc_3474353b3ff7e75fffe4312b2cda9bcc`，版本 `ver_0c3f4aba8d9e63e26e25cadaadee8de0`。同一时段，12 月 2 日曾读回成功的一个正式 News 文档也出现相同错误。正文及哈希验收留待对象存储恢复后复验。
- Trends 手动任务 `ctask_sf_unified_trends_validation_20261203` 匹配美国 Trending Now RSS 热榜，窗口 `[2026-12-03T03:19:00Z, 2026-12-03T03:24:00Z)`。1 抓取／1 入库／0 重复，水位为窗口截止时间。文档 `doc_121a013b6eba0ae39d17f7c3bc4fcd94`、固定版本 `ver_3128d9763da022d343434b9e5f67f7e1` 已从后台独立读回，版本及哈希匹配。执行期间原 Web 验证任务继续续租。新旧文档的同一时段对照见 `multisource-storage-control.json`。

候选 r3 的定向本地回归 164 项、28 个子测试，冻结包适用回归 155 项、40 个子测试，同生产镜像断网回归 77 项。冻结包另有 5 个基线不兼容测试，旧一轮全仓检查排除了 17 项依赖本地缺失的 11 月冻结目录的用例。各组测试与现网任务分开计数。证据见 `output/collector-reuse-20261203/` 的 `multisource-validation-handover.json`、`multisource-validation-watch.jsonl`、`multisource-news-fixed-version-readback.json` 和 `multisource-platform-readback-latest.json`。

11:41 从正在运行的容器读回代码和启动状态，确认原 Web 正式 r4、News／Trends 各自的实时和监测运行器，以及 Maps 实时均在运行。比对确认三来源验证包相对 Web 正式 r4 的采集相关文件差异为上述四个调度及协议模块。正式 Trends 与候选的热榜关键词扫描方法一致，旧实时入口与候选在任务处理及投影上仍有差异，正式切换前仍需回归这些入口。证据为 `multisource-production-compatibility.json` 和 `multisource-routing-differences.json`。

11:42 从后台重新校验 12 月 2 日旧正式路径的 News、Trends 周期任务历史。两组各有同一计划连续两条成功任务，次轮 `since` 等于首轮水位减 60 秒。该证据属于原正式路径。新候选验证计划的暂停原因尚未确认，现网接口没有计划级恢复入口，`dispatch-due` 只能全局按数量派发。证据为 `legacy-production-scheduled-rounds-recheck.json`。

### 验证应用归属与 News 自动两轮

前一验证 spec 的 `owner_id` 是文本 `searchflow-validation`，调度保持暂停。核对既有验证应用 `SearchFlow Keyword Validation 20261201` 确实具有 Web、News、Trends 订阅权限，数据集限制为 `validation_raw`。使用该应用真实 ID 创建 News spec，只提交关键词参数，由调度器计算时间窗。五分钟计划创建后保持活跃，并立即自动生成首轮任务，无需全局派发。

| 轮次 | 任务 | `since` UTC | `until` UTC | 水位 UTC | 抓取／入库／重复 |
| --- | --- | --- | --- | --- | --- |
| 1 | `ctask_1232f38899440d10c2f7e695479c09aa` | `2026-11-26T03:49:33.707924768Z` | `2026-12-03T03:49:33.707924768Z` | `2026-12-02T04:54:07Z` | 1／0／1 |
| 2 | `ctask_6a8c49297235167b41e95ac0ac15ee76` | `2026-12-02T04:53:07Z` | `2026-12-03T03:54:33.709824383Z` | `2026-12-02T05:11:16Z` | 1／0／1 |

两个任务都由原验证 Agent 完成，命中了先前小量手动验证已持久化的两篇不同文档，两轮都未重复写入。第二轮复用了首轮游标，起点精确等于首轮水位减 60 秒。此前发生对象存储报错的路径已通过验证应用 Consumer Key 重新读取两轮涉及的固定版本，正文及哈希均匹配。第二轮文档为 `doc_0bc4c2e923fba457eb4e54cc7ef05ee6`，固定版本 `ver_6b4b33c3aca83cfcfcece48c44815cb8`。

通过现有验证应用拥有的订阅接口暂停该验证计划，后台复读确认同一计划为 `paused`。两把临时 Consumer Key 均已吊销，吊销后读接口返回 HTTP 401。这次发现管理后台创建的调度只要归属有效应用，就能通过应用的订阅接口操作。未修改正式应用权限或正式计划。证据 `multisource-news-owned-scheduled-rounds.json`、`multisource-scheduled-runner-proof.json`、`multisource-news-owned-consumer-proof.json`、`multisource-news-owned-schedule-cleanup.json`。

### Trends 自动两轮及正式实时兼容

继续沿用验证应用与原验证 Agent。美国热榜词 `martha stewart` 来自同一运行环境实际 RSS。自动首轮 `ctask_b0983cc554ca03fc7273f82a7cc465fd`，窗口 `[2026-11-26T03:57:27.710448464Z, 2026-12-03T03:57:27.710448464Z)`，水位 `2026-12-03T03:57:27.710448464Z`，1 抓取／1 入库／0 重复。自动次轮 `ctask_dd9e0183400168bde29996116d1e999a`，窗口 `[2026-12-03T03:56:27.710448464Z, 2026-12-03T04:02:27.708143887Z)`，0 抓取／0 入库／0 重复。文档 `doc_c23642809a611f88611616f0f482e70c`、固定版本 `ver_726a272e166f1924066b399cd56b0aac` 正文及哈希通过。作为对照，`lakers score` 自动两轮均为零条。两个验证周期均已暂停，后台复查及临时 Consumer Key 吊销均通过。证据 `multisource-trends-owned-schedule-cleanup.json`。

实际正式 News／Trends 共用的旧冻结包通过实时兼容探针三项。候选 r3 在 UTF-8 PostgreSQL 上复现两个回归，分别是 Trends 不带条件时的默认关键词曲线和无效条件的原错误码；News 原代理恢复用例通过。合并候选 r4 复用工作树已有的 `middle_collector.py`，恢复正在运行的旧 Trends 解析逻辑并保留现行图片数量校验。相对合并候选 r3，139 个 Python 文件只有这一文件不同。相同环境定向三项通过，适用冻结回归 134 项和 40 个子测试通过。两项定向范围外测试已分别记录，News 代理恢复用例已纳入定向验证。首轮 PostgreSQL 测试误用 SQL_ASCII，修正后在 UTF-8 环境重跑，失败日志保留。候选 r4 已上传采集机暂存目录，同镜像、UID 1000、只读及断网条件下另有 6 项通过，尚未接管 Web 在途验证任务。

11:59 只读核对 Web 窄范围样本，任务关键词与数据库 campaign 关键词均为 `site:cp.catapult.org.uk battery`。前 9 页的 78 次观察中，19 条已解析链接属于其他域名，59 条目标地址仍未知，0 条具有上游显式发布时间。该样本暂时无法证明站点范围和发布时间覆盖。12:04 与 12:05，第 10 页按原任务冷却后先后收到两次普通 HTTP 403，12:08 实际恢复并保存该页。第 11 页 12:08 收到普通 HTTP 403，12:09:32 重试时收到验证码，保存同一页的冷却截止 12:39:32。12:13 从原验证容器的 PostgreSQL 再次读回，10 个已确认页保留，仍无入库回执和水位。出版方元数据核验在分页结束后执行。证据 `multisource-web-scope-diagnostic.json` 和 `multisource-web-watch-continuation.jsonl`。

12:15 只读核对交接后保存在隔离库的第 3 至 10 页。八次成功请求的原关键词和 OpenSERP 回显均与任务一致。回执中未包含 Google 最终搜索 URL，无法独立核对 Google 实际采用的关键词。当前 80 次观察中，21 条已解析至其他域名，59 条仍未解析，0 条带上游显式发布时间。继续用原任务编号观察第 11 页，证据 `multisource-web-page11-cooldown-watch.jsonl`。

12:18 至 12:20 从 Marsyoo 后台确认冷却期间的续租仍有效，原验证 Agent 在第一次失败后已重领同一任务，当前 `attempt_count=1 / max_attempts=2`。正式 Web 计划仍暂停，正式 spec 与已派发任务均为 `max_attempts=1`。中台 OpenAPI 的创建订阅与创建 spec 请求支持 `max_attempts`。下一条 Web 验证周期需显式配置 `max_attempts=2` 并核对实际派发值，才能验收 r4 的跨租约恢复；正式计划在验证和管理员验收后再调整。已核对正式及验证两套 Web 配置仍为 11 页，均使用同一 OpenSERP 入口，共享服务健康。证据 `web-cooldown-platform-retry-budget.json`。

12:39:39 冷却后，第 11 页返回普通 HTTP 403，记录两分钟退避。12:41:45 原任务再次收到验证码，并在保留前 10 页和下一冷却截止的情况下释放。Marsyoo 确认 `failed`、`attempt_count=2 / max_attempts=2`，无水位和文档 ID，同一验证范围无待领或在途任务。

12:44 验证容器在排空后从合并候选 r3 切换到 r4。同一验证 Agent、同一连接和 10 条 PostgreSQL 任务记录的摘要均保持一致。已回读候选代码哈希及同一身份注册。r3 验证回退容器保留，正式 Web 没有重启或切换。证据 `multisource-candidate-r4-validation-switch.json`。

12:45 使用原验证应用创建 Web 周期 `csched_sf_unified_web_retry_validation_20261203`。仅 `validation_raw`，新词 `sodium ion battery research`，每轮最多 3 条、11 页，两次中台尝试，两小时周期。首轮为 13:13 新加坡时间，晚于旧任务最终冷却结束时间。12:46 后台复查为 `active`，未提前派发，正式计划仍为 `paused`。收到首轮后核对任务的实际尝试预算和时间窗，若首轮失败，暂停该验证计划并保留证据。若首轮通过，复核第二轮起点、去重和固定版本读回，再暂停验证计划。证据 `multisource-web-owned-spec.json` 与 `multisource-web-owned-schedule-verified.json`。

13:13:00 该验证周期自动派发 `ctask_460cdf269bce0267fb64a72109541fc1`。后台与采集日志核对一致，由原验证身份 `collector-google_search-prod-be831050` 领取，实际两次尝试预算、交付上限 3。窗口为 `[2026-11-26T05:13:00.708421358Z, 2026-12-03T05:13:00.708421358Z)`。完成前 3 页，保存 27 条结果出现，其中 7 条解析到目标链接，20 条仍未解析。上游尚未给出显式发布时间，发布方元数据核验在完成分页后执行。第 4 页 13:14 收到普通 HTTP 429，13:16:39 再次请求时触发验证码，续租中的原任务等待到 13:46:39。13:17 后台确认仍有有效租约，未入库或提交水位。下次计划派发为 15:13 新加坡时间。证据 `multisource-web-owned-round1-dispatched.json`、`multisource-web-owned-round1-cooldown.json`、`multisource-web-owned-schedule-watch.jsonl`。

验收脚本现在会拒绝将首轮已交付的文档误计为次轮新增的计数。针对该回归的失败样本先复现，修复后关键词监测、Maps 监测与验收脚本共 81 项、42 个子测试通过。已有 News 和 Trends 自动周期与固定版本证据用同一脚本重新核对通过。

### 第二个正式 Web 周期与发布时间核对

13:33 后台确认另一条正式任务 `ctask_3726d2d9ccce570be883a2a3376f410f` 由 `csched_6b326e19a445ed46c1f6e18a9d27e703` 自动派发，正式数据集 `social_media_raw`，上限 3 条，实际 `max_attempts=1`。该计划已暂停，已派发的任务仍运行。13:27 第 3 页验证码冷却后实测恢复，随后保存第 4、5 页。第 6 页 13:28:15 返回 HTTP 429，13:30:20 重试时收到验证码，冷却截止 14:00:20 新加坡时间。13:33 仍无确认回执和水位。证据 `production-web-second-schedule-watch.jsonl`。

14:00 冷却到期，正式任务恢复第 6 页并保存第 7 页。14:00:57 第 8 页再次触发验证码，冷却至 14:30:57，前 7 页保留，暂无确认回执或水位。证据 `production-web-second-schedule-continuation.jsonl`。

复用现有 `PublicationReader` 对验证任务前 3 页中 7 条已解析链接做只读核验。1 条有精确的窗口内发布时间，1 条有精确的窗口外发布时间，1 条发布方只给出日期 `November 20, 2025`，整天都在本轮窗口前。其余 4 条未取得可核验的发布时间。这一步未请求 Google，也未领任务、入库或提交水位。

日期筛选候选 r5 复用原发布方元数据读取器。只在已知发布日的所有时区可能范围都落在窗口外时排除该条目，已有快照仍保留。窗口边缘或窗口内只有日期的条目维持未核验状态。测试覆盖日界线、冲突证据、保存后恢复和 11 页完成后只入库可信条目。候选仅替换 2 个 Python 模块。工作树定向回归 145 项及 53 个子测试，冻结包隔离 PostgreSQL 回归 155 项及 41 个子测试，同线上镜像断网回归 67 项通过。冻结包中一个 Maps 实时用例在 r4、r5 都缺 `place_delivery`，未纳入候选三来源通过范围。News 实时代理刷新用例在两版均通过。

13:47 验证任务第 4 页按原冷却时间恢复，随后完成第 5 页。第 6 页 13:47:47 触发验证码，再次进入冷却。13:51 验证运行器切换到 r5，切换前后 11 条 PostgreSQL 任务记录摘要一致。同一身份持有原任务，保留前 5 页、14:17:47 的冷却截止和未提交水位状态。13:52 后台确认原租约已续至 13:54:15，仍是第一次尝试。13:54 只读确认前 5 页共有 44 次结果出现，11 条有目标地址，33 条尚未解析，搜索响应无显式精确发布时间。没有重启或切换正式运行器。证据 `multisource-candidate-r5-validation-switch.json`、`multisource-candidate-r5-lease-verified.json`。

### r6 验证交接与自动重领

14:15:48，新加坡时间，使用原验证采集器身份切换至 r6。相对 r5 只替换 `middle_keyword_publication.py`，补充显式发布方日期元数据，并允许在检查同域、HTTPS 和 robots 规则后跟随最多两次发布页重定向。交接前后 11 条任务日记摘要一致，原任务、前 5 页、冷却时间及续租保留。工作树定向回归 149 项及 56 个子测试，冻结包隔离 PostgreSQL 定向回归 165 项及 62 个子测试，排除 3 项依赖此候选未包含的 Maps 功能的用例。相同线上镜像断网回归 71 项通过。

14:17:58 第 6 页再次收到验证码。采集器保留进度并请求重试。14:22 平台确认同一任务由同一身份重领、处于运行状态，已消耗 1 次、上限 2 次，租约有效。14:23 采集器确认仍从第 6 页等待至 14:47:58。只读复查正式任务前 7 页有 50 次结果出现，其中 34 次仅存 Google 跳转地址。验证任务前 5 页有 44 次结果出现，其中 33 次仅存 Google 跳转地址。两条任务的搜索结果均无明确发布时间字段。

r6 对验证任务前 5 页的 11 条已解析目标链接独立核对出版日期。1 条有窗口内精确发布时间，3 条有窗口外精确发布时间，2 条只提供日期且可确认在窗口外，5 条发布时间仍无法确认。链接探测未请求 Google、未入库或推进水位。证据见 `multisource-candidate-r6-validation-switch.json`、`multisource-candidate-r6-lease-verified.json`、`web-platform-r6-followup.jsonl`、`web-journal-r6-followup.jsonl` 和 `multisource-r6-postgres-scoped-regression.log`。

14:31 正式原任务从同一断点恢复并保存第 8 页，第 9 页收到 `google_captcha`，冷却至 15:01:20。前 8 页有 59 次结果出现，18 次有目标地址，41 次尚未解析，0 次在搜索结果中含明确发布时间，仍无回执或水位。复核正式生效页数 11，持续供给、正文开关均为关闭。证据 `web-journal-r6-followup.jsonl`。

14:48 验证原任务冷却后成功保存第 6 页，随后推进至第 8 页。第 9 页收到 HTTP 429，等待约两分钟后恢复并继续完成第 10 页。14:52:35，第 11 页收到验证码并进入冷却。14:53 核对原任务仍在运行，前 10 页有 89 次结果出现，21 次有目标地址，68 次尚未解析，0 次在搜索结果中含明确发布时间。未确认写入或提交水位。证据 `web-validation-r6-reclaim-watch.jsonl`、`web-journal-r6-followup.jsonl`。

### 正式 Web 采全 11 页与 r8 验证交接

15:01:45，正式 `OpenAI` 任务 `ctask_3726d2d9ccce570be883a2a3376f410f` 恢复第 9 页并保存第 10 页。15:02:22，已保存全部 11 页，正式计划仍暂停。Marsyoo 和采集机分别确认失败码 `google_search_publication_unknown`、71 次结果出现、47 次未能确认目标地址、0 个确认文档、水位为空。此轮已证实验证码冷却及断点续采生效，同时暴露独立的发布时间覆盖缺口。证据 `web-production-page-nine-watch.jsonl`、`web-platform-r8-preflight.json`。

对验证任务前 10 页的 21 个目标链接只读核验。r6 确认 1 条有窗口内精确时间，4 条有窗口外精确时间，2 条可按可靠日期排除，14 条日期未知。r8 在原发布页查不到日期时，只对明确 DOI 使用 Crossref 的发布元数据。15:14 在验证机用相同的 10 页数据重放，按可靠日期排除数增加到 5，仍有 11 个目标链接无日期证据、68 次结果出现缺目标网址。日期只有天级且落在本轮窗口时，仍需核验。重放未请求 Google、未写采集日志或中台文档、未提交水位。

15:08:05，验证实例原位切换 r8。冻结包相对 r6 只修改 `middle_keyword_publication.py` 与 `middle_keyword_sources.py`，原验证身份、任务、前 10 页、冷却截止和全部 11 条任务状态摘要一致。15:08:42 中台确认原任务租约已续到 15:10:27。正式 Web 容器未切换，回退保留 r6。

工作树定向 122 项及 54 个子测试、冻结包定向 84 项及 34 个子测试、同线上镜像断网 13 项通过。隔离 PostgreSQL 运行中，旧 Maps 冻结契约缺 `place_delivery` 的已知用例再次失败，失败日志保留。只验收 r8 实际包含的功能时，通过 167 项及 62 个子测试，排除 4 项，其中 3 项依赖较新的 Maps 实现，1 项依赖未打入包的迁移脚本。证据 `web-validation-r8-full-publication-probe.json`、`multisource-crossref-r8-regression.log`、`multisource-r8-postgres-scoped-regression.log`、`multisource-r8-postgres-applicable-regression.log`、`multisource-candidate-r8-validation-switch.json` 和 `multisource-candidate-r8-lease-verified.json`。

15:23，同一验证任务从第 11 页恢复并采全。99 次结果出现中 76 次缺目标网址，11 个目标链接查到发布方或 Crossref 证据。平台将首轮标为 `failed / google_search_publication_unknown`，尝试 2／2，未提交水位。首轮窗口为 `[2026-11-26T05:13:00.708421358Z, 2026-12-03T05:13:00.708421358Z)`。一个窗口内结果有正式 `accepted` 回执，使用验证应用独立读回 `doc_bcbe6c93310fabe81eabba008c4f28a2` 的固定版本 `ver_2214047a8a84d3d4b2b534f5e8b3ba08`，版本及正文哈希匹配。入库成功一条只证明单条交付，整个窗口仍未确认。

计划到期时首轮仍运行，首轮终态后调度器自动派发任务 `ctask_02b9b282d77c398e95e09a234b16e9f0`，窗口为 `[2026-11-26T07:23:23.708174478Z, 2026-12-03T07:23:23.708174478Z)`，无继承水位。仅暂停自己创建的验证计划后续派发，已派发任务保留。15:29 复查第二条任务已保存前两页，第 3 页按原逻辑冷却至 15:54:34。暂停请求返回 HTTP 200，首次解析脚本预期的响应嵌套层级不符，之后管理员读回确认 `paused`。临时 Consumer Key 已吊销，复查 HTTP 401；正式计划和权限未改。证据 `web-validation-r8-watch.jsonl`、`web-validation-r8-partial-receipt.json`、`web-validation-r8-fixed-version-readback.json`、`web-validation-r8-schedule-admin-readback.json`、`web-validation-r8-second-dispatched-progress.json`、`web-validation-r8-key-revocation.json`。

### r7 Maps 共用原身份候选

复用 `ParallelMapsRunner`、`MapsPhases`、Maps 传输和原 PostgreSQL 队列。合并运行时由原采集器做唯一注册并报告总负载，Maps 继续用其已有的查询、回执、固定版本核验和单任务心跳。正式 Maps 领取限定 `google_maps_raw`，仅监测的验证范围限定 `validation_raw`。合并进程和旧 Maps worker 争用同一数据库锁，互斥测试确认并跑会在注册前退出。Maps 任务失去租约时走已有失败状态，不因传输层错误类型差异进入反复等待。

工作树和隔离 PostgreSQL 冻结包各通过 243 项及 102 个子测试，服务器同镜像、只读、断网验证通过 49 项。候选在采集机 `collector-multi-source-candidate-20261203-r7` 暂存，139 个文件哈希逐项一致，未启动或切换运行器。冻结验证首次缺 Maps 测试夹具，第二次发现旧冻结队列仍有固定 4 条上限，补入仓库已有 Maps 队列实现后完整重跑通过。线上镜像无 pytest，断网测试使用其原生 `unittest`。

14:46 独立核对两把既有 Collector Key。正式仍只允许 `google_search` 两类任务写 `social_media_raw`，验证仍只允许 Web、News、Trends 的 `keyword_search` 写 `validation_raw`。正式 Maps 实时部署允许 100 个执行槽，现用 Maps 配置没有评论覆盖二进制及浏览器缓存字段。14:50 正式日志还有 1 条 Web 监测、1 条 News 实时、1 条 Trends 实时任务处于运行中，无在途 Maps 网站任务。身份整合通过本地回归，线上仍须验证 Maps 来源覆盖、扩充原身份授权、排空旧工作并部署验收。证据 `multisource-maps-r7-frozen-regression.log`、`multisource-maps-r7-server-offline-unittest.log`、`multisource-maps-r7-live-scope-check.jsonl`、`multisource-maps-r7-production-drain-readonly.json`。

15:20，四来源冻结候选 r9 在 r7 上叠加已用于隔离验证的 r8 日期修复。隔离 PostgreSQL 运行该冻结包的 246 项及 102 个子测试通过，未排除测试。采集机暂存目录 `collector-multi-source-candidate-20261203-r9` 的 139 个 Python 文件哈希全部一致。r9 尚未启动，Maps 仍无真实两轮覆盖证据。证据 `multisource-maps-web-r9-frozen-regression.log`、`multisource-maps-web-r9-staged.json`。

### r10 日期补证与原身份 Maps 验证

15:33 复查 Web 首轮，76 个未解析结果均为不同的 Google `/goto` 封装，参数无明示的公开目标网址，原任务无已解析的相同封装。复查另 12 个已有目标网址，未发现可直接采用的首次发布时间。Springer 文章 URL 明示 DOI `10.1007/s41918-024-00215-y`，其 Crossref 记录的 `issued` 与线上发布日期均为 `2024-05-07`。r10 在现有 DOI 核验里识别 Springer 的 `/article/` 路径。已用原任务观测记录及真实 Crossref 响应重放，证实该结果早于窗口。无额外 Google 请求、入库或水位写入。证据 `web-validation-r8-publisher-shapes.jsonl`、`springer-r10-live-registry-replay.json`。

r10 本地定向 117 项及 54 个子测试，完整冻结包隔离 PostgreSQL 246 项及 102 个子测试，同线上镜像断网 3 项通过。15:40 先对原验证实例实施仅含日期修改的 r10-web，15:45 在核对验证权限后切换四来源 r10。两次均沿用原 Web 在途任务、身份、前两页、冷却截止和 12 条 PostgreSQL 任务记录摘要，保留回退容器。四来源切换准备首次发现旧 Maps 容器以 bind 形式暴露挂载，改用规范化挂载记录后验证通过，首次准备失败没有重启容器。

15:39，沿用原 gosom 评论二进制和浏览器缓存对两个预计各一条评论的公开地点做有界预检。两次均匹配同一预期地点，商家列表覆盖为 `single_place`，各取到报告中的全部 1 条评论及精确发布时间，最近 7 天均为零。无中台任务、入库或水位写入。此前 22 条只返回 5 条的较大样本失败仍成立。

15:45 已从 `/v1/collectors/me` 核对原验证 Key 新范围仅加入 `google_maps`，仍限定 `keyword_search / validation_raw`，原正式 Key、正式运行器未切换。验证应用也仅加入 Maps 平台，保留验证数据集与周期订阅权限。15:48 针对 `BLOOMORA FLOWER Vending machine (The Adelphi)` 建立 150 秒验证计划 `csched_sf_maps_bounded_validation_20261203`，250 米、最多 5 个地点、最多入库 2 条、平台只尝试 1 次。15:49 确认由同一个原验证身份领到自动首轮任务。证据 `r10-maps-validation-collector-scope.json`、`r10-maps-validation-switch.json`、`maps-r10-bounded-source-preflight.jsonl`、`maps-r10-scheduled-receipt.json`、`maps-r10-platform-watch.jsonl`。

15:58 使用 Consumer API 核对 Maps 两轮均成功。首轮 `ctask_2df335ffdfce3cfbb768c0a2306a7d8c` 水位 `2026-12-03T07:48:53.709498965Z`，次轮 `ctask_c6ae517394c10f8c64b273727bc51d8f` 的起点 `2026-12-03T07:47:53.709498965Z` 恰好早 60 秒。两轮均核实同一商家的一条有日期评论位于窗口外，均为 0 抓取／0 入库／0 重复。另一商家的 5 条评论也均能取得，其中最新日期 `2026-11-26T04:47:09.450994Z`。第二个计划实际首轮起点为 `2026-11-26T07:53:07.713246609Z`，中台调度没有采用 spec 里提交的更早 `since`，所以首轮也是 0 条。两条 Maps 验证计划均已暂停。下一次有数据的测试须选实际窗口内有已核实发布日期的评论。证据 `maps-r10-empty-rounds-verification.json`、`maps-r10-dated-scheduled-terminal.json`、`maps-r10-subscription-readback.json`。

同一时刻复核 Web 次轮 `ctask_02b9b282d77c398e95e09a234b16e9f0`。15:54 结束冷却后，第 3 页再次触发验证码，原尝试以 `google_search_page_unconfirmed` 释放。中台随即让原身份重领，保留第 1、2 页，无水位。15:58 状态为运行中，下一次等待截止 `2026-12-03T08:24:45.993552Z`（新加坡时间 16:24:45）。两条 Maps 任务均由同一验证身份完成。证据 `web-r10-second-task-watch.jsonl`、`web-r10-second-admin-followup.jsonl`、`r10-journal-followup.json`。

### Maps 评论入库两轮与 r11 正文映射

16:15 已核对同一小范围商家 `Sushiro Funan` 的自动周期 `csched_sf_maps_positive_validation_20261203`。同一原验证身份取到来源报告的全部 3 条有精确发布时间的评论，验证计划在两轮后暂停。

| 轮次 | 任务 | `since` UTC | `until` UTC | 水位 UTC | 抓取／入库／重复 |
| --- | --- | --- | --- | --- | --- |
| 1 | `ctask_0df6148b788e2238cd3d136a06eb8356` | `2026-11-26T08:10:45.709217264Z` | `2026-12-03T08:10:45.709217264Z` | `2026-12-01T12:30:45.540936Z` | 2／2／0 |
| 2 | `ctask_1ebd2095538a28ed7598f04b5dfcb4fd` | `2026-12-01T12:29:45.540936Z` | `2026-12-03T08:13:15.710333276Z` | `2026-12-03T08:13:15.710333276Z` | 1／1／0 |

次轮按首轮游标续采，起点精确回退 60 秒。3 条固定版本均可读，例如 `doc_c78c3661b37382cfc08a8f202abb45e8` 的 `ver_a69007f4e3ceb9a7e592948f31caaddf`。r10 的这 3 个版本正文为空，原评论文字在发现摘要中，不能用空正文哈希作为评论正文验收。对照地点报告的总评论数为 10、6、9，实际各只取得 5 条，完整性检查均拒绝该样本。证据为 `maps-r10-positive-two-rounds-readback.json`、`maps-r10-positive-second-receipt.json`、`maps-r10-in-window-preflight.jsonl`。

r11 复用 `middle_keyword.build_message` 为非空 Maps 评论填写 `content.body_text` 并声明 `body`。冻结范围仅涉及这一生产文件以及对应测试。隔离 PostgreSQL 246 项、102 个子测试通过，线上同镜像断网 82 项通过。第一次线上回归少挂载测试依赖 `scripts`，补齐后复跑通过。16:23:22 切换同一个原验证容器，17 条日志摘要一致，Web 原任务、前 2 页、冷却时点和未提交水位状态均保留。正式容器未切换。证据为 `maps-r11-frozen-postgres.log`、`maps-r11-server-offline.log` 和 `maps-r11-validation-switch.json`。

16:24 的手动样本是一条仅有评分的记录，固定版本空正文与来源一致。16:27 使用同一商家另一条有正文的评论做单条历史窗口验证，任务 `ctask_sf_maps_positive_body_validation_20261203` 的窗口为 `[2026-02-19T07:46:00Z, 2026-02-19T07:48:00Z)`，实际发布时间为 `2026-02-19T07:46:49.369239Z`。1 抓取／1 入库／0 重复。`doc_bc5e5af185768570c1e61773a5803692` 的固定版本 `ver_b6d0040ee531691b0b652d85f463697f` 读回 94 字符，哈希与只读来源预检一致。这是 r11 正文验收，自动两轮证据来自 r10 的另一商家。临时 Consumer Key 已吊销并验证 HTTP 401。证据 `maps-r11-positive-body-watch.jsonl`、`maps-r11-positive-body-source-match.json` 和 `maps-r11-temporary-consumer-key-revoked.json`。

16:26 验证 Web 从第 3 页冷却断点恢复并保存第 4 页。第 5 页两次收到 HTTP 429 后，采集器沿用原限流退避；验证任务继续续租，无水位。16:31 对前 4 页只读复核，38 次结果出现有 29 次缺目标地址。9 个目标链接中，复用现有发布方核验确认 1 条在窗口内、2 条在窗口外，6 条日期仍未知或精度不足。未额外请求 Google、写入任务或提交水位。证据 `web-r11-cooldown-watch.jsonl` 和 `web-r11-partial-publisher-probe.json`。

16:34 确认同一验证任务第 5 页限流后成功恢复，前 7 页已保存。第 8 页再次出现验证码，冷却计划为 17:03:52 新加坡时间到期，无入库回执及水位。中台仍暂停正式及验证计划的新派发，已派发的验证任务继续按断点运行。证据 `web-r11-fifth-page-followup.jsonl`、`web-r11-live-recovery-followup.jsonl` 和 `web-r11-admin-state.json`。

### r12 合并前排查

Maps 并行运行器在网站实时任务存在时会跳过中台领任务，即使还有闲置执行槽。r12 在没有网站排队、仍有空闲槽且没有另一条监测任务占位时，调用现有 `DirectTasks.claim` 只领取 `keyword_search`。隔离 PostgreSQL 验证真实网站任务、原身份与 `google_maps_raw` 中台监测领取可以并存。冻结包回归 248 项及 106 个子测试，线上镜像断网 24 项通过。16:56:08 切换原验证实例，19 条日志摘要、Web 前 7 页、原验证码等待及同一采集身份均保持。验证密钥仍只有监测权限，实时与监测并存的测试使用隔离数据库，正式四来源运行器未切换。证据 `maps-r12-frozen-postgres.log`、`maps-r12-server-offline.log` 和 `maps-r12-validation-switch.json`。

16:42 正式数据库仍有两条反复重试的实时任务。后台独立确认 News `ctask_b042062848fd1aa557865c14f4ec8f9a` 已于 12 月 3 日 08:24:59 新加坡时间取消，Trends `ctask_01c78ba5f21edbcc7d65be9d70a1810b` 已于 12 月 2 日 08:16:49 取消。旧运行器每次心跳收到 HTTP 404 后都保留本地运行状态。将现有 `DirectTasks.pulse` 的 404 租约失效逻辑回移到原正式 News、Trends 实时运行器。16:51 已确认两条任务都保留记录并移至 `lease_lost`，没有重新采集、上报完成或手工修改任务状态。版本范围只有 `middle_direct.py`，线上断网 4 项通过。原监测容器、正式 Web 和测试实例在这两次切换中保持原状态。证据 `legacy-live-task-platform-r12.json`、`legacy-live-missing-task-news-switch.json` 和 `legacy-live-missing-task-trends-switch.json`。

实时小样本发现 Trends 的中台回执省略 `dataset_id`，旧客户端拒绝已创建的查询。候选沿用新版的响应校验，只有字段缺省时允许继续核对身份，显式数据集不一致仍失败，结果及固定版本仍校验实际数据集。首个 Trends 关键词曲线探针已由原身份实际领到，随后上游限流，平台耗尽两次租约尝试并记为 `timeout`。News 首次小样本提交返回限流，后台当时无新增任务。16:41 的正式 Key 仍仅允许 `google_search / social_media_raw`，合并正式授权未满足。证据 `legacy-live-trends-envelope-shape.json`、`legacy-live-trends-probe-terminal.json` 和 `r12-production-scope-and-drain.json`。

16:59 两个原正式实时运行器挂载 `legacy-live-envelope-20261203`。该版本仅在 404 修复包上更新 `middle_platform_client.py`，原身份及权限延用，断网 5 项通过。生产客户端用同一 Trends 已失败任务读回响应并正确返回失败。17:00 原 News 身份完成单条实时结果，回执 `accepted`，固定文档 `doc_ea7c779fd33ccd41cbc035f9492b1448` / `ver_65012211020ec74b65f5b6ea5c62d89a` 读回通过。17:01 原 Trends 身份完成单条热榜，回执 `accepted`，固定文档 `doc_9a12215df1f956a49fe2e1bcc2d0e3cb` / `ver_388eaa45850472d14b3a15f83c525744` 读回通过。两项从已验证的 Consumer 请求走真实中台并校验指定版本及提交哈希。关键词曲线仍只得到上游限流失败证据。证据 `legacy-live-envelope-switch.jsonl`、`legacy-live-envelope-real-readback.json`、`legacy-live-news-post-update-readback.jsonl` 和 `legacy-live-trends-hotlist-post-update-readback.jsonl`。

### Web 两次自动派发的结果

2026-12-03 17:06 新加坡时间，原验证身份冷却后从第 8 页恢复并保存第 11 页。17:10 中台与采集机交叉核验，验证计划 `csched_sf_unified_web_retry_validation_20261203` 下两条任务均为 `failed`，错误均为 `google_search_publication_unknown`，未提交水位。验证计划与正式计划均为暂停。正式 Web 同样有一条已采完 11 页后因发布时间证据不足而失败的记录。

| 轮次 | 观测 | 无法确认目标地址的 Google 跳转 | 已有目标地址、日期仍无法确认 | 窗内且中台确认入库 | 已证实在窗外 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `ctask_460cdf269bce0267fb64a72109541fc1` | 99 | 76 | 12 | 1 | 10 |
| `ctask_02b9b282d77c398e95e09a234b16e9f0` | 100 | 75 | 20 | 1 | 4 |

读取的数据集是 `validation_raw`。第一轮已有固定版本读回。第二轮的 `accepted` 回执为文档 `doc_0636919ace9d8e8a121a5ee86976135f`、版本 `ver_3dc97ec15a2a2ab14fdd8afaf26eb977`，本次未读回该版本。第二轮因首轮没有水位，在原计划的七天初始窗口模式下派发。两条失败记录不能用来验收水位回退一分钟。

17:12 复查第二轮 20 个已知地址，7 个可读页面仍无可核实日期，7 个在 robots 检查阶段停止，4 个源站返回 HTTP 403，2 个连接不可用或链接格式不受支持。新增可核实日期 0，未发起 Google 搜索或写入。后续维持原采集器、11 页以及严格发布时间窗口。通用关键词若继续要求完整覆盖，应补齐可信目标地址及发布证据，或限定到发布数据可核验的授权来源。若业务实际追踪的是「这次搜索中新出现了哪些链接」，需用搜索观察时间和快照差异作为独立业务口径，再对齐中台契约。持续供给不属于本次验证。证据 `web-r12-eighth-page-watch.jsonl` 和 `web-r12-two-round-terminal.json`。

17:07 News 的只读对照中，无时间提示 RSS 返回 101 条，日历日期提示返回 100 条，`when:3h` 返回 64 条且都在最近三小时内。三种查询均包含无提示样本中已知的 6 条窗内内容。此单次观测不能证明覆盖任意 `[since, until)`，尤其是调度延迟或历史回填窗口。采集参数未变。正式状态迁移预演报告 News 可导入 3 条、Trends 0 条，实际写入 0。

### r13 发布日期解析修复

复查第二次 Web 任务的可读源站，确认有两种原解析器漏掉的发布时间格式。美国能源部页面明确给出 `2023-10-12T10:04:06-0400`，规范化为 `2023-10-12T10:04:06-04:00` 后可判断在窗外。另一个源站只声明 `2026-10`，按整月和时区余量判断也在窗外。若月份可能与任务窗口相交，依然标记时间无法确认，且不能产生供入库的时间戳。Marsyoo 任务和水位解析沿用原来的严格校验。

两个复现用例在旧代码上失败，改后本地相关测试 123 项及 57 个子测试、同线上镜像断网 76 项通过。2026-12-03 17:22（新加坡时间），原验证容器原位更新 r13，采集身份和 19 条历史任务日志哈希一致，更换时 0 条在途任务。切换预检首次因 Docker 将 OOM 开关默认值从 `null` 展开为 `false` 停止，原容器还在运行。确认两者语义和其余配置一致后复用已创建候选进行切换。回退容器为 `searchflow-original-multisource-validation-20261203-r13-rollback`。正式 Web 容器版本仍为 r4。

切换后用 r13 在采集机对原任务的两条真实源站地址做只读复查，两条均确认在窗外，新增 Google 搜索与写入均为 0。原失败任务及水位没有改写。按这两条新证据复算，第二次任务可验证的窗外观测由 4 条增至 6 条，仍有 75 条缺目标地址和 18 条缺可信时间。此修复没有产生新的自动验收轮次。证据 `web-r13-publication-precision.json`。

### r15 Maps 评论数确认为零

原 gosom 地点详情解析会把评论数字段缺失折叠成整数零。原关键词适配为了避免虚报水位，一律拒绝零条。新版在原评论二进制的详情解析中保留「明确为数值零」标记。原关键词运行器只在其所在地点覆盖已验证且评论列表确实为空时允许完成空窗口。原二进制的默认零、缺字段、字符串零和数量冲突仍拒绝。

17:50 原验证实例切换 r14 后，真实复测发现新版二进制未纳入原哈希校验，验证入口立即拒绝。回退 r13 后补上评论专用哈希，保留旧评论二进制兼容，并用实际挂载产物验证实时入口仍拒绝它。r15 隔离 PostgreSQL 回归 131 项及 81 个子测试，同镜像断网 11 项，gosom 地图和运行器包测试通过。17:55 同一验证实例切换 r15，19 条任务日志摘要完整，0 条在途任务，保留 r13 回退容器和原正式运行器。17:49 正式 `/v1/collectors/me` 返回 HTTP 200，原身份仍只获 `google_search / social_media_raw` 权限。

17:56 新版真实来源复查了两个既有公开商家样本。`Natures Vision Optique` 确认单地点覆盖，有 5 条／共 5 条评论并通过校验。`Nanyang Old Coffee @ Stamford` 确认单地点覆盖、列表为空，但地点详情没有明示数值零，返回 `google_maps_review_count_unknown`。这验证了新版可正常处理有评论的地点，并在默认零时继续拒绝推进水位。明确数值零的成功分支只有回归用例证据。两次复查都没有向中台领任务或写数据。证据 `maps-r15-explicit-zero-verification.json`。

### r16 Maps 订阅参数与 Web 文档读回

Marsyoo 的客户订阅 OpenAPI 提供 `options` 对象，先前的 Maps 后台验证任务使用 `source_options`。r16 在原 Maps 参数解析入口接受这两种字段。相同参数得到相同的断点范围，两份非空参数冲突时拒绝采集。定向隔离 PostgreSQL 回归 133 项及 85 个子测试通过，实际发布镜像的断网参数检查通过。18:09 新加坡时间，同一验证身份从 r15 更新到 r16，19 条日志交接前后一致，0 条在途，正式 Web 版本保持 r4。证据 `maps-r16-validation-switch.jsonl`。

18:11，使用只获 `validation_raw` 授权的验证应用请求创建一条 Maps 客户订阅，接口返回 HTTP 403，未创建计划。当前 Google Maps 平台默认路由为 `google_maps_raw`，具体是哪条平台授权规则拦截尚未确认。临时 Consumer Key 已吊销，原 Key 再请求返回 HTTP 401。证据 `maps-r16-customer-subscription-contract.json`。

18:06，Web 第二轮已入库的文档 `doc_0636919ace9d8e8a121a5ee86976135f` 通过管理后台读取固定版本 `ver_3dc97ec15a2a2ab14fdd8afaf26eb977`，版本和内容的存储哈希一致，错误版本请求返回 HTTP 404。该任务仍为失败，水位为空。证据 `web-round2-admin-fixed-version-readback.json`。

18:13，管理后台仅向 `validation_raw` 下发一条携带 `options` 的 Maps 手动任务 `ctask_2546a9496b82bf1f6f4a5d19c27f26ee`。同一验证采集器使用指定坐标、250 米半径和最多 5 家的范围完成来源请求，命中单地点。地点详情报告共有 4 条评论，本次只返回 3 条，任务以 `google_maps_reviews_unconfirmed` 结束，未提交水位或文档。相同商家先前的两轮通过证明的是当时的样本，两轮验收不能推导为后续每轮都能拿全评论。证据 `maps-r16-options-task-final.json` 和 `maps-r16-options-task-journal.json`。

18:16，另一条携带 `options` 的手动任务 `ctask_1e1646d6f22d0642b4fad8be32564cec` 使用 2026-02-19 的两分钟历史窗口，1 抓取、0 新入库、1 重复，发布水位为窗口结束时刻。原文档固定版本再次从管理后台读取，内容哈希和正文哈希均与历史样本一致。这证明新参数形态可触发原采集、去重和水位流程，任务未关联自动计划。证据 `maps-r16-options-positive-final.json` 和 `maps-r16-options-positive-fixed-readback.json`。

### r17 Web 发布日期及 Maps 路由复核

18:25，管理后台读回 `SearchFlow Keyword Validation 20261201` 应用已启用订阅并允许 `google_maps`，但只授予 `validation_raw`。正式客户订阅依照平台路由选择数据集，现网 Maps 对应 `google_maps_raw`。正式 Maps 应用可以访问 `google_maps_raw`，但其订阅开关关闭，正式采集器也只有 `live_query` 权限。客户订阅入口要在验证环境端到端验收，需要平台在测试环境把客户订阅和验证采集器接到同一个测试数据集，或提供按验证应用隔离的订阅路由。证据 `maps-subscription-route-policy.json`。

18:28，同一验证身份切换到 r17，保留原 21 条日志和 0 条在途任务。仅修改 `middle_keyword_publication.py`，复用原发布方元数据读取和日期窗口判断。仅由页面自身的 canonical 和主文章标题定位旁边明确标注的 `Published:`，只有日期时继续按整日及其时区余量判断能否排除。首轮回归运行时验收脚本的五个来源覆盖子用例和一个水位测试未通过。对应验收脚本实现落盘后重跑，122 项及 81 个子测试通过，候选镜像断网测试通过。正式实例保持 r4。

对第二轮已保存的 Surrey 大学链接重读来源，r17 实际得到 `Published: 21 October 2026`，可确认在该轮 11 月 26 日至 12 月 3 日的窗口外。补齐后第二轮 100 条的诊断口径为 75 条缺目标链接、17 条目标已知但缺可核验日期、7 条确认窗外、1 条入库。第二轮中台任务仍为失败，原水位仍为空。本次只读回放产生 0 次新 Google 搜索、0 次入库。证据 `web-r17-surreypublisher-replay.json`。

### r18 News 日期窗验收与 r19 Web 跳转等待

19:14，同一验证容器切换到 r18。三个模块沿用本地已有候选实现。News RSS 按任务日期范围请求，遇到上限时拆分并保存已确认区间，按真实发布时间过滤。仍触顶或请求失败时不推水位，已确认记录可保留回执。Trends 当前热榜快照不能证明历史窗口完整。冻结候选在隔离 PostgreSQL 上通过 116 项及 80 个子测试，9 项针对其他本地候选改动的测试未纳入该范围。相同镜像断网复验通过。

`csched_sf_news_date_windows_validation_20261203` 由中台自动派发，关键词为 `sodium ion battery`，每轮最多 2 条。时间为 UTC。

| 轮次 | 任务 | `since` | `until` | 水位 | 抓取／入库／重复 |
| --- | --- | --- | --- | --- | --- |
| 1 | `ctask_f4b7fc5561dff4c625dc5659517a256e` | `2026-11-26T11:16:21.709131289Z` | `2026-12-03T11:16:21.709131289Z` | `2026-11-27T19:42:40Z` | 2／2／0 |
| 2 | `ctask_4d19b13cab69cd095d1a178746cd6bf2` | `2026-11-27T19:41:40Z` | `2026-12-03T11:18:51.712383075Z` | `2026-11-28T06:55:20Z` | 2／2／0 |
| 3 | `ctask_d53980dd0d0c6adfc436091797ecd786` | `2026-11-28T06:54:20Z` | `2026-12-03T11:21:21.708862285Z` | `2026-11-28T12:12:00Z` | 2／2／0 |

每轮日期查询返回均低于 RSS 上限。三轮交付的 6 个固定版本均经 Consumer 读回并核对内容哈希及文本哈希。首次暂停错用了计划 ID，返回 404。用订阅 ID 成功暂停前中台已派发第三轮。并发读回遇到 HTTP 429，改为串行后六个版本均通过。验证计划已确认暂停，临时 Consumer Key 已吊销。证据 `news-r18-two-round-acceptance.json`、`news-r18-serial-proof-*.json` 和 `r19-platform-schedule-status.json`。

Web 单页对照中，普通查询 9 条观测里 8 条缺目标地址，带日期提示的查询 8 条观测里 6 条缺目标地址，另外 2 条由发布方确认在窗口内。样本支持日期提示改善这一页的日期相关性，尚不能证明覆盖，因此没有改变监测查询。核对线上冻结代码另发现，调用层已设 25 秒，传输层仍硬编码 12 秒，丢掉了历史现场收到的 17 秒和 21 秒正常同源跳转。复用已有等待逻辑后，兼容回归从 3 处失败变为 9 项及 7 个子测试通过，相同镜像断网通过 9 项。

19:23，r19 只更新验证容器的 `free_google.py`，保留原身份和 24 条任务日志，Web 页数仍为 11。19:24 真实首页复测收到 `google_captcha` 并停止，未领取、入库或提交水位。正式 Web 仍为 r4，正式和验证 Web 周期均已暂停。证据 `r18-web-date-probe.jsonl`、`r19-web-date-probe.jsonl`、`r19-validation-switch.jsonl` 和 `r19-runtime-final.jsonl`。

### Web 站点限定诊断

原手动样本第 1、2、3、10 页的已解析链接包括零售和经销站点。第 3 至 10 页的 OpenSERP 请求回显保留 `site:cp.catapult.org.uk battery`，从采集机的 OpenSERP 构建源码复现也确认第 11 页生成的 Google 请求保留完整 `q` 和 `start=100`。当时线上响应未记录浏览器最终搜索地址。

复用仓库已有 `patches/openserp-google-observed-url.patch`，从采集机现存构建目录在隔离环境构建诊断二进制。原 URL、结果选择器、观测字段测试及新增离线对照通过。对照用同一个响应同时保留原站点限定请求和模拟的不同浏览器最终地址。Python 采集响应保留这两个字段，并对地址中的凭据字段脱敏。产物已暂存到采集机 `/home/azureuser/searchflow-releases/openserp-observed-url-20261203/openserp-observed-url`，SHA-256 `7454b36acbb3e4e183a58fea35cd3c0eb9017784976a8f9479c56e8c32b70ffb`。同线上镜像、断网和只读条件下，候选服务成功启动并通过 `/ready`。正式和新周期验证仍使用原共享 OpenSERP。证据 `openserp-observed-url-regression.log`、`openserp-observed-url-stage.log`、`openserp-observed-url-readiness.log`。

17:39 用临时 OpenSERP 在坚持原限速、冷却与验证码设置的前提下，实测两个关键词各一次第 1 页。复用既有页面诊断函数，临时在成功响应后保存 HTML，使用无公网端口的实例和 tmpfs。常规 Web 上限仍为 11 页。`site:cp.catapult.org.uk battery` 在浏览器最终 `/search` 的 `q` 参数内完整保留，但所采到的两个结果在 Google DOM 中分别显示 `supplyside.com` 和 `www.ebay.com`，也与实际解析地址一致。这排除了此次样本由本地代码丢 `site:` 或把正确站点结果解析成外站的假设。站点限定不能作为此样本的来源完整性证明。

原验收词 `sodium ion battery research` 第 1 页有 9 条观测，全部使用 Google `/goto`，原流程实际确认 2 条。检查了 9 个对应结果块的 HTML 属性及跳转参数，没有发现明示的外部目标网址。9 个结果块有可见域名，但域名无法确定文章地址。当前证据支持继续核对有授权、能提供原始链接和发布时间的来源，不能用域名或数字参数拼出数据。两次探测只产生标记为诊断的本地页面记录，两个本地任务均已停止，没有创建中台任务、注册身份或写入中台。临时容器已移除，生产 OpenSERP 健康，正式和验证采集器运行版本仍为 r4 和 r13。证据 `web-dom-source-diagnostic.json`。

## r4 有界的平台重试与验证准备（10:10 新加坡时间）

对比原持续采集与 Web 监测代码，确认同一页的冷却后探测仍出现验证码时，r3 会以 `retry=false` 释放任务。r4 保留同一租约内的尝试上限。需要再次延后时保存该页的冷却时间、完整页和原采集身份，向 Marsyoo 上报 `retry=true`。平台根据任务最大尝试次数决定是否重发。即使马上重新领到，也要等原冷却结束，且只继续缺页；显式拒绝仍然终止。继续使用原采集和调度入口，无自动解验证码、额外入口或代理切换策略变化。

相比实际 r3 部署的 139 个 Python 源文件，r4 只修改 `middle_keyword_sources.py` 的 `SourceScanner.web_page`。10:10:41 发布到原 `searchflow-middle-live-1`，复用 `collector-google_search-prod-c0fc2624`。回退容器 `searchflow-middle-live-1-backup-20261203-r4`，更新时没有在途 Web 任务。相关本地回归 190 项、76 个子测试，冻结包适用范围 111 项、28 个子测试，同生产镜像隔离测试 72 项通过。冻结包仍明确排除上轮已证实不兼容的 3 项本地较新 Maps/Trends 测试。

管理员会话恢复后，七份接入文档和 `/openapi.yaml` 均返回 HTTP 200，OpenAPI 标记 0.1.0。文档明确验证和生产 Agent 隔离，Key 可在同一 Agent 上轮换，任务 `retry=true` 受 `max_attempts` 限制。后台确认原生产任务状态 failed、`max_attempts=1`，且关联计划已暂停，因此 r4 不会重跑这条历史任务。

利用已有 Web 验证身份 `collector-google_search-prod-be831050`，创建一次性 `validation_raw` 验证任务 `ctask_b86113074a20433c5fdb08897f7c7b43`。关键词是一个已有发布时间样本所属站点的窄范围搜索，输出最多 3 条、按原配置扫 11 页，平台最多 2 次尝试。表单填写的下次执行时间未写入平台回执，后台将其置为立即待领取；为保留同一来源的冷却，本次使用已有验证身份的单次容器等待至 10:30 再执行。后台已确认该范围仅此一条待领任务。它只验证单次端到端，周期调度及水位仍需连续两轮证据。

Web、Maps 的已有验证 Key HTTP 200，范围均为对应来源的 `keyword_search / validation_raw`；News、Trends 原服务器验证 Key 返回 401。后台生成表单显示自动绑定新 Agent，未通过该表单绕开同一身份约束。News 和 Trends 的原正式实例、Maps 服务原样保留。证据在 `output/collector-reuse-20261203/` 的 `deployment-r4.json`、`validation-scope-r4.json`、`admin-task-proof-r4.json`、`web-validation-task-r4-created.json`、`web-validation-r4-runtime.json`。

11:00:33 新加坡时间，测试任务第 3 页冷却后再次收到验证码。r4 保存新的冷却至 11:30:33，前 2 页及 17 次结果出现保留。管理员接口确认任务回到 `pending`，`attempt_count=1 / max_attempts=2`。在该验证范围确认无其它待领 Web 任务后，原单次容器用原 Key、原身份和 journal 重新领取同一任务。11:01:48 后台显示 `running` 且续租正常。仍无入库、水位或两轮证据。

同一 Web 验证 Key 已通过后台编辑范围扩展到 Web、News 和 Trends，实际 `/v1/collectors/me` 读回仍限定 `keyword_search` 和 `validation_raw`。正在运行的 Web 验证任务继续按原来源工作。正式权限和正式来源进程未切换。

## r3 继续整改与在途任务交接（08:41 新加坡时间）

重新核验生产发现，原 Web 身份现已持有真实 `keyword_search` 任务 `ctask_52d9d73c50fbf00e0bc40d891b81c96e`，关联计划 `csched_b0fea2c2603383c9b00470150d6863f2`。任务关键词 OpenAI，窗口 `[2026-11-26T00:19:34.708703747Z, 2026-12-03T00:19:34.708703747Z)`，上限 3 条。已保存第 1、2 页，第 3 页返回验证码，按既有机制冷却到新加坡时间 08:56:29。此前“没有真实关键词任务”的结论仅适用于早先检查时点，不能继续作为当前状态。

本轮新复现：`fail` 上报超时后，独立 Runner 的 tick 会重发已保存的失败，但原位 DirectTasks 直接调用 advance 时绕过了这条恢复逻辑，可能重新采集。已将失败通知恢复收敛到共用 `Runner.advance`，tick 复用同一入口，不增加采集器、领取循环或状态库。新增 PostgreSQL 回归先明确失败，修复后通过；另补原位调度器重建后保持冷却、原页续采、不重扫第一页的测试。

相对 r2 的生产包只改变 `middle_keyword_runtime.py` 中 `Runner.advance`、`Runner.tick`。更新前要求只有同一身份持有、至少尚有 5 分钟冷却时间的关键词在途任务，且没有网站或其他实时在途；同时校验包差异及断点摘要。更新后原任务状态 SHA-256、前两页及 `retry_at` 完全一致，未提交水位、未提前搜索、未更换身份。回退为已认识关键词状态的 r2 容器 `searchflow-middle-live-1-backup-20261203-r3`，不是更早 live-only 版本。

当前部署目录 `/home/azureuser/searchflow-releases/collector-reuse-20261203-r3/realtime`，启动 UTC `2026-12-03T00:41:28.99813466Z`。发布后核对运行、重启数 0，启动／生效／监测页数仍为 11，持续供给及正文仍 false；原 worker、Maps、News、Trends 启动时间未改变。共享运行模块 SHA-256 为 `c5e91b19dc70730238850cca7abe1fd793e00b4195c7b657363200f4dc826721`。

验证记录：

- 本地相关八组回归 188 passed、76 subtests；冻结包适用范围 109 passed、28 subtests；原生产镜像、UID 1000、只读根、禁外网 71 unittest OK。三组范围有重叠，不能相加当作不同测试数。
- 首次冻结包检查还运行了本地新增 Maps/Trends 功能的三项测试，三项失败；用未改的 r2 包复跑同样三项全部失败，确认是原冻结包与本地较新功能不一致。没有把它们改成跳过或宣称全量通过；适用范围重跑明确排除这三项，原结果保留。
- 首次发布保护检查因 macOS 打包附带 `._*.py` 元数据而拒绝更新，原容器未停止；清理本轮候选的元数据后重新核对，才实际发布。后续归档关闭这些元数据。
- 只读观察脚本首次缺少 `/app` 的 Python 导入路径，未读取任务即退出；补明确 `PYTHONPATH=/app` 后重启观察，不新领任务或重复搜索。

证据：`deployment-r3.json`、`production-health-r3.txt`、`production-keyword-progress-r3-before.json`、`production-keyword-watch-r3.jsonl`，均位于本轮证据目录。当前任务在正式数据集 `social_media_raw`，本轮仅观察并保留已有任务；不能用它替代要求的验证密钥／测试数据集先验收。管理员登录页仍显示已有邮箱找不到账户，页面再次交给用户，没有再次猜测或提交登录。当前 Consumer 订阅列表仍为空，并不否定原采集器已经实际领到这条计划任务。

此前真实实时回归通过仅证明那两条任务；当前新增的两条实时任务为 `serp_page1_blocked`，说明 Google 来源拒绝仍会发生，不能宣称 Web 实时长期稳定或所有请求都通过。当前监测任务恢复结果、完整 11 页、可靠发布时间及连续两轮仍须继续实测。

### r3 真实冷却恢复（08:56–08:58 新加坡时间）

只读跟踪同一任务确认：08:56:42 原第 3 页冷却结束后采集成功，前两页保持原断点；随后继续到第 8 页，错误记录清除。08:57:49 第 9 页出现新的验证码，保存新的冷却截止 09:27:49，前 8 页保留，仍无 checkpoint、入库回执或完成报告。这已经证明原位部署后的同一任务实际经历“等待→原页恢复→后续分页→另一页等待”，但不是完整窗口或两轮通过。

08:58 四个原采集身份 `/v1/collectors/me` 均 HTTP 200：Web 仍仅 google_search、两种任务；News、Trends、Maps 仍分别只有原来源的 live_query。管理员权限缺口尚未改变，不继续为它们另注册监测身份。证据 `scopes-r3.json`。

09:05 对已保存的八页做纯只读复算：56 次结果出现、21 个非空目标链接，Google 返回字段中 0 条含精确发布时间。此时出版方核验尚未执行，不能把 0 条上游时间理解为最终 0 条可核验内容。证据 `partial-publication-evidence-r3.json`。

09:28 同一任务已在第二次冷却后成功恢复第 9 页，随后保存第 10 页；第 11 页遇到验证码，保留 10 页并冷却至 09:58:14。第一只只读观察于 09:28 结束时间窗，任务未停止；已继续观察同一任务编号。仍无回执或水位。

09:46 通过现有 Web Consumer Key 查询该计划的任务历史，接口返回 HTTP 404。凭现有读权限可以观察原采集器的任务日志，无法独立从平台读取该计划的两轮历史及确认下一轮派发，需要该计划所属租户授权的读权限。证据 `production-subscription-access-r3.json`。

09:58:25 第 11 页等待结束后再次返回 `google_captcha`。原 Runner 按已有有界策略上报失败，收到对应任务的上报确认后把本地状态置为 `failed / keyword_released`。09:59 复查仍是该终态，前 10 页保留，未执行完整窗口的发布时间筛选、未入库、未提交水位。生产容器继续运行，重启数仍为 0；当时未观察到第二条任务。证据 `production-keyword-watch-r3-continuation.jsonl` 与 `production-keyword-progress-r3-final.json`。

## 为什么之前一直没有整体跑通

1. 接入层走偏：之前按任务模式和来源另起监测运行器，底层虽调用原搜索代码，但身份、领取循环、日志分散；没有满足“扩展原采集器”的要求。这是接入实现的问题，不是用户操作错误。
2. 等待恢复没有完整接入原调度：早期遇到验证码或普通 403 就结束；后来虽能等待，独立循环仍不等于原实时分发器。整合过程中还复现了两个不同问题：监控睡眠会挡住网站调度；即使让出线程，持有监控任务也会挡住外部实时任务领取。两种问题不能只修其中一种。
3. “能搜到”与“通过发布时间监测验收”不是一件事。实时搜索交付当前结果，监测还要求发布时间窗口、完整扫描、安全水位及跨轮去重。Web 日期缺失、Maps 商家没有内容发布时间、评论抓取不完整，以及来源授权不足，都不会因为实时搜索成功而自动消失。

一个采集器不等于一个网络通道。目标是原身份、原调度及状态管理承载多种任务；Web 仍用原 OpenSERP 和代理健康管理，News 仍用原 RSS，Maps 仍用原 gosom。不能为了表面统一把 News 或 Maps 冒充 Google Web。

## 本轮已经修改和部署什么

| 项目 | 实际处理 |
| --- | --- |
| 注册身份 | 复用 `collector-google_search-prod-c0fc2624`，原 Key 已允许 live_query 和 keyword_search；只扩展原注册能力，不换 Key 或新建身份 |
| 任务领取 | 原 DirectTasks 按 task_type 分发；实时仍读 query，监测仍用已有 KeywordTask 解析 keyword/keywords |
| 状态与断点 | 原 PostgreSQL `sf_middle_direct_tasks.state.keyword` 适配已有 Journal/Runner；不为该 Web 实例再开 SQLite 或独立领取循环 |
| 监控等待 | 每完成一页、等待冷却或入库回执时持久化并让出调度；正常续租，不在实时线程睡 30 分钟 |
| 外部实时请求 | 监测冷却时仅额外领取 live_query，不额外领取另一条 keyword_search；可执行任务优先于冷却任务 |
| 双任务续租 | 执行实时任务时用原心跳流程同时续租已持有的监测任务；监测租约丢失只结束监测，不误伤实时任务 |
| 采集与退避 | 复用原 make_discovery、代理健康及页级退避；监测固定 11 页，保存页级失败、重试时点和已确认结果。没有自动求解验证码，也不保证来源解除拒绝 |
| 入库 | 监测复用既有协议 Runner 和原 Collector 传输，明确使用 normal 队列；实时仍用原 realtime 链路。取得持久化回执后才报完成 |
| 独立验证实例 | 确认无 active 任务后停用两只旧 News/Trends 验证实例，restart=no；Compose 加 legacy-keyword-validation profile，保留原日志和回退配置 |
| 原业务保护 | 未开启持续供给或正文，未重启原 worker、News、Trends、Maps；Web 生效配置、启动环境和监测页数均为 11 |

原正式 News/Trends 监测实例仍保留，不能未经权限迁移就停掉客户功能。本轮不是“已经只剩一个运行进程”：当前相关运行进程为原 worker、Web/News/Trends 实时、Maps，以及两个正式监测实例，共七个。进程数也不等于注册身份数。下一步应扩展原身份并迁移，不继续新增独立采集器。

## r2 阶段的版本与发布范围

最终 Web 冻结目录：`/home/azureuser/searchflow-releases/collector-reuse-20261203-r2/realtime`。

保留原容器名称 `searchflow-middle-live-1`、原镜像、原数据挂载和网络。最终启动时点为 UTC `2026-12-02T17:13:25.339724153Z`；发布回执确认同一 agent、两类任务、restart_count=0。第一次原位整合发布之后，复查发现外部实时领取饥饿，再发布 r2 修正；没有隐瞒第一版缺口。

冻结包基于原线上 `web-live-deadline-delivery-20261119`，不是覆盖本地整棵工作树。只修改八个已有文件并引入六个已有监测适配模块；原函数 AST 对比及改动白名单在 `output/collector-reuse-20261203/frozen-scope-r2.json`。这只能证明改动范围，不代替运行验收。Maps 原实时容器本轮未切换或启用监测。

回退容器为 `searchflow-middle-live-1-backup-20261203-r2`，第一轮部署前的原容器另行保留。回退前核对所有在途租约及已持久化状态；有 keyword_search 在途时不得直接切回不认识该任务类型的更早实时代码。备份容器 restart=no，不自动并行运行。秘密配置仅在服务端 private 目录保存，不进入证据日志或仓库。

## 自测与真实回归

1. 外部实时领取饥饿、冷却任务续租和租约丢失隔离先复现为三项失败；修复后通过，并补充实时领取限流不破坏监控冷却状态的回归。
2. 最终本地隔离 PostgreSQL/Redis 相关回归：240 passed、93 subtests，0 skipped。覆盖协议、调度、11 页恢复、等待、租约、入库、边界、Maps 既有功能等；不是全仓测试。
3. 基于原线上冻结包的隔离 PostgreSQL 回归：92 passed、30 subtests。不能把未纳入该冻结包的本地新 Maps/Trends 功能宣称为已上线。
   同镜像、UID 1000、只读根目录及禁外网的 80 项测试通过。测试容器首次遗漏 scripts 验收工具挂载，产生两个导入错误；补齐 QA 挂载后全部重跑通过，没有删除用例。
4. 最终版本真实实时任务：`ctask_4193f94f8a7935ccb4a4ab95af9c4c65`，live query 为 `lq_fce83f863d64aac7743d965a28efe1b8`。同一原 Web agent 执行成功，交付 1 条，回执 accepted。文档 `doc_d8a34cda473b020ae8dcf0ec40cb4974`、版本 `ver_61cb93f6c0eb2a96f6d03f9980738b30` 固定版本读回及原有 payload/hash 校验通过。这是直接 Consumer 实时路径，不是浏览器 UI 验收。
5. 首次原位版本也完成一条独立真实实时任务 `ctask_c5ee85498e6caae5d3017fa47a531fde` 并固定版本读回。该测试脚本初次读回漏传 direct 状态中的 query 绑定，修正验证脚本后沿用同一幂等键读回，没有重新采集来掩盖错误。

## 剩余验收门槛

| 来源／目标 | 当前结论 | 还缺什么 |
| --- | --- | --- |
| Web 原实时流程 | 本轮原身份真实任务及固定版本读回通过 | 本轮未操作网站 UI，不宣称全站浏览器验收 |
| Web 关键词监测 | 原身份双模式已部署；模拟和数据库集成通过，迁移后真实监测两轮尚未执行 | 有效验证任务、完整 11 页、真实发布时间依据、两轮水位与固定版本读回；历史验证码/未知日期失败不改写 |
| News/Trends | 已有正式两轮证据，原业务保留 | 原实时 Key 仍仅允许 live_query；需扩展原权限再迁移正式监测，不用另一把 Key 假冒同一 agent |
| Maps | 原实时商家搜索保留；监测适配尚未启用到原生产实例 | 原 Key 缺 keyword_search 权限；商家快照没有发布时间，评论对照样本 22 条仅取得 5 条，不能报完整水位。需先核对监测对象及契约，不能擅自把商家变更需求换成评论监测 |
| 一个总身份覆盖全部来源 | 尚未实现 | 原 Web Key 仅允许 google_search；需由管理员扩展既有身份的平台/数据集权限，再接原来源分发，不能串用受限 Key |
| 无线真机 | 之前仅验证连通和 Google App 显示搜索 | 本轮未把监测部署到手机，也未完成手机采集入库或两轮验收 |

Web Consumer 只读查询订阅接口 HTTP 200、列表为空。管理员会话已恢复，后台独立确认原正式计划已暂停、首轮失败。测试数据集的小量单次验证已在运行。单次终态与实际入库读回核对后，再用周期计划逐来源验证连续两轮。

本轮证据目录为 `output/collector-reuse-20261203/`；历史来源与两轮记录仍见 `docs/marsyoo-keyword-monitor-2026-12-01.md`。

## Maps 原提供方诊断（2026-12-03 01:29 新加坡时间）

继续复用已部署的 gosom 评论二进制、冻结 Python 适配和只读浏览器缓存，对同一地点 `The Community Coffee The Adelphi` 做一次有界来源诊断。没有挂载 Collector Key，没有注册、领取、入库或提交水位，也没有改动原生产 Maps 容器。

现场再次返回一个地点，明确的商家列表覆盖标记为 single_place；该地点总评论数为 22，主响应仅有 5 条，扩展评论为 0。新诊断确认：浏览器会话内的评论 RPC 和原 HTTP 回退都返回 HTTP 403；已有 DOM 回退报告读到 3 条并在 3 条停住，但最终没有增加可交付的扩展评论。本次只保留数量及错误分类，没有保留原始评论 ID，因此不能仅据此断言这 3 条全部重复。

这把排查重点从“中台是否丢数据／是否漏翻页入库”转到来源访问及覆盖：入库前已没有完整评论，不能靠修入库计数或放宽完整性检查通过。没有证据表明本次是 JSON 解析失败，也不能从 HTTP 403 单独推断具体拒绝机制。不能把换代理、改请求头或另换访问入口当作已解决来源拒绝；不绕过验证码、登录或访问限制。

诊断命令退出码 1 表示来源完整性检查未通过，不是生产运行器崩溃。没有在没有正确修复依据时再次部署同一代码。证据为 `output/collector-reuse-20261203/maps-provider-diagnostic.json`。后续仍须确认 Maps 监测对象：商家发现／变更需对应快照契约；如果确实监测评论，需要具有授权且能证明窗口覆盖的来源。管理员登录和原身份授权迁移门槛不变。

这次 Maps 诊断使用匿名文档入口，HTTP 401。后来通过恢复的管理员会话读取新版文档，结论见顶部合并候选。01:29 的生产快照中 Web 仍为 r2，重启数 0。原 Maps 启动时间和重启数相同，诊断容器已退出移除，持续供给和正文均关闭。这次 Maps 诊断未创建平台任务。
