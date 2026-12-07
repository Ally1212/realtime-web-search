# Marsyoo 采集器契约修复、部署与验收

日期：2026-12-07，新加坡时间。范围为本仓库 Google Web、News、Trends、Maps 的六个生产采集器及原多来源验证实例；另在 validation_raw 运行明确标记的合成协议 fixture。不修改其他采集项目，不扩大权限，不修改中台代码。

## 结论

已修复最新审计确认的两类 P1：live claim 截止时间交接、关键词新轮次事件身份。另补入库预检、分类背压及恢复保护，并以各线上冻结版本为基线最小发布；不是覆盖整个脏工作树。

本地相关回归最终 **444 passed、199 subtests passed、0 skipped**。Web、News、Trends、Maps 各一次新建真实 live query，共 12 条 accepted，全部独立固定版本读回，逐条校验生产消息的 `raw_payload_hash` 和 `platform_payload_hash`。News 两个独立普通任务各交付 3 条，确认不同事件键仍归并到相同 canonical document。

**原验证实例的401已定位并解决，不再是接入阻塞。** 原 Key 于12月4日21:27新加坡时间过期，后台“启用”只代表未吊销，并不代表未过期。本轮为同一 Agent、相同权限签发临时新 Key，正确重建验证实例并部署四文件补丁；实际配置读取、注册和心跳均恢复成功。真实 News 验证任务分别交付51条、0条、39条，非空两任务的90个固定版本引用全部独立读回并核对正文文本哈希；暂停、重启、恢复也已实测。

**本次契约修复已部署并完成上述自测，但四来源所有模式的完整适配仍不能宣称完成。** 宽词 News 七日窗口触顶，任务正确保留失败及100条部分交付；100个固定版本引用也已读回。四来源异步补报、null不覆盖和原事件重放只由明确的合成协议 fixture 验证，不冒充生产来源指标采集能力。验证实例测完后已主动停用、停止并回收临时 Key，生产六服务保持运行；详见新增续验章节及未完成边界。

## 最新文档依据

- 本轮重新认证读取索引、九份相关 Markdown 和 OpenAPI，均 200，无跳转；与同日审计的十份原文字节一致。
- 索引 snapshot：`41771cb5b375c294d180038cacfdfeb5bbfa7f46162160aafacfe6b7cfdadebc`。
- 索引 SHA-256：`9731ab78722bcddb494e806f8bc63e1031bb00489df4557fd48cb1fc2e4461b0`，不是 snapshot 值。
- 原文及哈希：`state/marsyoo-docs-recheck-20261207-current/`。另补读 collection-modes，确认标准关键词的窗口为 `[since, until)`。
- 契约入口：<https://www.marsyoo.com/internal/llms.txt>；相关章节为 live-query-onboarding 的 deadline、ingest 的 identity、ingest-preflight 及 collector-acceptance。
- 12:11 新加坡时间续验再次认证读取索引及凭据、接入、验收、排错、readiness五份最新Markdown，snapshot未变，清单见 `continuation-3/docs-manifest.json`。
- 文档 Bearer 仅用于文档读取；业务自测使用各自 Collector/Consumer 凭据。本轮仅按已有授权范围轮换验证凭据、创建临时 fixture 凭据，没有扩大原生产或验证 Agent、客户应用的权限，不输出完整 Key。

## 修复行为

| 项目 | 新行为 | 边界 |
| --- | --- | --- |
| live claim 校验 | 缺失、非法、到期分别为 deadline_missing、deadline_invalid、deadline_exceeded；不重新合成预算、不自动重试 | 普通 keyword_search 不强加 live deadline |
| 授权面隔离 | 移除 Collector 使用 Consumer 补查采集 deadline 的依赖和注入 | 网站客户自身的 status/results/固定版本读取保留 |
| 采集预算 | 搜索运行器传递 collection_stop_at；Maps 定位、等待、HTTP/search 共用 claim 剩余时间 | 不恢复退役 Images；遗留 Images 的本地硬化未作为启用功能发布 |
| 到期收尾 | 先持久化提交标记；只有到期前已提交的原事件可有限确认回执，最多到 hard deadline+120 秒；重启不续期 | 到期 unknown 回执不再 bulk、不再采集；暂停、取消、失租规则仍优先 |
| 已完成读回 | 已完成且持有 receipts 的网站任务、readback_pending 不因旧采集预算到期被取消 | 仍须通过 Consumer 结果授权及固定版本身份校验 |
| 事件身份 | 标准关键词键绑定 dataset+task_id+内容 identity；link_discovery 另含 scope | 内容 identity 不变；原 journal 消息、旧键、received_at 不重建 |
| 写入预检 | 正式 bulk 前按原 messages validate；200 valid:false 明确拒绝 | 不把 HTTP 200 当成数据合法；安全摘要保留 index/code/field，省略可能回显原值的 message |
| 分类背压 | normal/realtime 独立缓存；至少5秒；available:false 或 accepting:false 均阻止新批次 | 网站线程副本共享原 Collector 的缓存，避免复制后高频轮询 |
| 退避 | 普通持久化覆盖 timeout、408、429 和所有5xx，重试原事件；预检 Retry-After 统一为数值 | 不宣称实现了文档所有可选 SDK、附件或熔断能力 |

## 部署与回滚

主审计目录：`state/collector-contract-repair-20261207/`。远端发布材料：`/home/azureuser/searchflow-releases/contract-repair-20261207-030021/`。

| 服务 | 范围 |
| --- | --- |
| searchflow-middle-live-1 | Web live 与原生产身份的 keyword |
| searchflow-middle-news-1 | News live |
| searchflow-middle-trends-1 | Trends live |
| google-workbench-backend-maps-1 | Maps live/keyword |
| searchflow-keyword-production-google-news-keyword-1 | News keyword |
| searchflow-keyword-production-google-trends-keyword-1 | Trends keyword |

1. 读取每个容器实际挂载源码，按不同冻结版本生成39个文件差异；逐文件 before/after SHA 校验，不带入本地其他功能改造。
2. 发布前确认无在途；先同镜像、只读文件系统、无外网运行 import/契约 smoke，再备份原文件。
3. 逐服务停止，二次检查是否抢到新任务，原子替换目标文件，启动并核对容器 ID、注册标识、运行源码 SHA 和日志。
4. 发布后审查补出两处问题：预检 Retry-After 字符串不兼容 Maps timedelta；线程 copy 前未初始化共享缓存。分别形成 r2（六个 guard 文件）与 r3（六个 client 初始化及 Maps client，共七文件）最小修订，均先失败回归、修复后通过。
5. 保留根目录、r2/backup、r3/backup 三层备份。完整回退需先排空/取消本次绑定任务，再逆序恢复 r3、r2、首轮原文件并核对哈希；新增 guard 在首轮完整回退时移除。不得在新采集器持有在途任务时直接回退。

两次门禁中断均保留记录：第一次同镜像 smoke 缺 PYTHONPATH，尚未部署；第二次 News 正常手动 start 将旧 RestartCount=1 复位为0，被错误门禁判为失败，已自动恢复原文件。门禁改为以本次 start 后的计数为基线再复验。发布准备期间另有外部 Web 任务到达，检测到 active 后停止发布，待其自行完成后继续，未取消它。

r3 发布途中连接侧流程中断，已确认前三项的持久回执且服务正常；改以服务器 nohup 保留日志，复用逐服务回执跳过已验证项继续，不重放已完成的变更。最终核验按六份持久回执到齐为门槛，不依赖启动进程名判断完成。

原 local-worker 未重启；未修改前端、数据库结构、原采集项目、代理配置或全局开关。启动与数据库 Web 页数均保持11；自动采集、正文、旧上传、旧领取均保持 false。

最终现场复验时间为11:52:06新加坡时间：六个服务均 running，自动重启计数0、相关在途0，39个文件与最终三层合并清单逐字节匹配；六份正式挂载源码的发布后 smoke 均通过，包含数值退避与线程共享缓存检查。原始回执和日志已取回 `state/collector-contract-repair-20261207/published-evidence/`，主回执为 `final-verification.json`。本任务隔离 PostgreSQL 已停止，保留测试容器供复验；未提交 Git，也未覆盖原有未提交改动。

## 测试与真实交付

### 代码与冻结版本

- 最终 PostgreSQL 相关套：`r3/final-regression.log`，444 tests、199 subtests，无跳过；隔离数据库仅用于本任务，不连接生产做测试写入。
- 各冻结版本 guard 最终10项全通过；live 版本的期限/收尾测试按适用模块分别运行，非适用项明确 deselect，不当作通过。
- 四个启用 keyword 的生产挂载版本各跑6项独立 HTTP/SQLite 回归，覆盖新轮次更新、同内容版本变化、旧 journal 恢复、队列等待、原批次重放。运行于服务器原镜像的无外网临时容器，不在生产数据库注入 fixture。
- 六个采集器各连续3次真实 API heartbeat 200，agent_id 与原身份一致，class/admission 正常。此为受控 API 探测，不冒称管理员后台 active 状态截图或生产主循环的三次心跳日志。
- 本次限定审查使用 OCR delegate 的文件/规则解析；范围只含本次 delta，未审查整个既有脏工作树。审查补出的退避类型、线程副本缓存问题已补回归，不据此声称全仓零缺陷。

### 新建 live query

| 来源 | live query | task | 结果 |
| --- | --- | --- | --- |
| Web | lq_41af61828460bf47353876001f3eb335 | ctask_72434628c3a5ace21b5a8e1b1c804a1b | 3 accepted、succeeded、3固定版本双哈希匹配 |
| News | lq_2ae64bedad31f94fc91bc0fd71d32a9a | ctask_5cae95acb317828d30eeeb4871da8282 | 3 accepted、succeeded、3固定版本双哈希匹配 |
| Maps | lq_0bcd7ba9281a81912a1285875b38ae4d | ctask_7d3cea0f8425da49858e0e74a29897e9 | 3 accepted、succeeded、3固定版本双哈希匹配 |
| Trends | lq_95670eeda793cff712e6af4e4529bfc1 | ctask_cff254cfd6da4a56a358969c8207d0ba | 初始429；11:47重试后3 accepted、succeeded、3固定版本双哈希匹配 |

四项逐条确认 claim deadline 与查询 deadline 相同、提交标记早于 hard deadline、grace未超过120秒，并将 results 文档集合与本次 receipts 深比较。不是“指定帖子/独立 QA 应用”的正式 deadline 签字用例，也不证明完整11页或整城市覆盖。

这里的双哈希仅指 raw_payload_hash 与 platform_payload_hash；content_hash 作为服务器返回值留存，未独立复算。通用 readback helper 的 run_item_schema_verified 标记仍为 false，不能把这12条观测升级为全部 run/item 字段或完整来源验收。

News 普通任务：`ctask_5263d97f9080c3643e14cd0bd0ef1fb8`、`ctask_71b6983e2f4bfdd4d2ab92e471d58130`，各3条，第二轮命中相同三篇文档但三个事件键全部变化；相同内容版本未凭空增加。任务来自 mode=once，订阅创建即 paused，没有开启周期采集。它们是两个独立24小时窗口，不替代“上一水位前一分钟”的连续周期验收。该路径完成后 journal 会压缩 rows，仅保留 receipts，因此这里只声明固定版本可读和事件/文档身份验证，不虚构与已删除原消息的哈希深比较。

首个普通自测已成功交付3条，但自测脚本错误地期待终态 journal 仍有 rows 而失败；修正只读验证脚本后实际又运行两个任务。首个数据保留，不因验收脚本错误删除。本轮不宣称 Consumer 创建接口幂等已验收通过。

正式 Collector 的四项只读 validate 负向探测：缺 content_type 得到200/valid:false/content_type_required；未授权平台及数据集得到200/valid:false/ingest_forbidden；非法批次对象得到400 invalid_json。未向 bulk 提交这些非法数据。原HTTP响应体保存在 `negative-preflight.jsonl`，不将逐项200拒绝冒充顶层403。

## 首次收尾复验与验证采集器候选（12:08历史状态）

证据目录：`state/collector-contract-repair-20261207/continuation-2/`。

1. 重新认证读取最新索引，HTTP 200、无跳转，snapshot 与上述值一致。12:02–12:03 新加坡时间仅 GET 已有四来源 live query，没有新建采集；12条原 accepted 对应固定版本仍全部可读，`raw_payload_hash` 和 `platform_payload_hash` 再次逐条匹配。四份 `*-postfinal-readback.jsonl` 保留原始结果；仍不声称独立复算 content_hash 或补齐 run/item 验收。
2. 12:08 再运行生产最终门禁：六个容器 running、RestartCount=0、相关在途0，39文件最终哈希匹配，各正式挂载源码的隔离 smoke 通过；11页与四项关闭开关不变。证据为 `production-final-verification.log`。本轮没有再次重启生产采集器。
3. 针对验证实例实际旧冻结源码，另准备仅涉及其启用 keyword 路径的四文件候选：`middle_keyword.py`、`middle_keyword_runtime.py`、`middle_ingest.py`、新增 `middle_ingest_guard.py`。候选差异与 before/after 哈希见 `validation-manifest.json`；没有将未启用 live 路径纳入这次候选，也没有部署或重启该验证实例。
4. 验证候选本地 guard 10项、真实 HTTP/SQLite 6项通过；服务器原镜像另以无外网、只读源码、不挂凭据的临时容器运行相同6项，全部通过。首次服务器测试因缺验收脚本依赖而失败；补挂仓库原验收脚本后复跑通过，没有放宽断言。记录见 `validation-guard-tests.log`、`validation-keyword-tests.log`、`validation-server-image-tests.log` 及 `validation-server-image-tests-retry.log`。本地本次新增期限/预检的28项集中回归也重新通过，见 `final-focused-tests.log`；不与前述444项相加冒充不同用例总数。
5. 验证实例实际运行配置与 `/app/quality-validation-key` 内容一致，base 为 `https://www.marsyoo.com`，文件600、纯文本，无 Bearer 前缀或换行。配置值与文件值分别 GET `/v1/collectors/me` 均401；12:08:52 再从实际运行配置复验仍为 `401 unauthorized`，未跟随跳转、未做写入。证据为 `validation-loader-audit.jsonl` 和 `validation-authorization-final.jsonl`。已排除本轮检查范围内的地址错误、文件未加载及格式错误，不能靠再次部署代码修复无效授权。

当时需要恢复原 `searchflow-original-multisource-validation-20261203` 的验证 Agent/Key，保持原来源、任务及 `validation_raw` 范围，不扩大授权。旧私密来源直接 bind 到 `/app/quality-validation-key`。轮换必须同时处理既有运行环境与单文件 bind 的旧 inode，不能只原子替换宿主文件便假定运行中实例已更新。本轮后续已按此要求完成轮换与部署，见下节；此段保留首次阻塞现场，不再代表当前状态。

## 401恢复、验证实例部署与续验（本轮最新）

证据目录：`state/collector-contract-repair-20261207/continuation-3/`。所有时间均为2026-12-07新加坡时间，另有说明除外。

### 1. 401的含义与实际根因

401 unauthorized 的含义是“本次请求所带凭据未通过认证”。它本身不能区分过期、吊销、Key错误或未加载，也不代表整个中台或所有生产采集器宕机。本轮先核对实际加载值与文件一致，再通过已登录管理员网页确认旧 Key 的 `expires_at=2026-12-04T13:27:24.942533Z`，即12月4日21:27已过期；`status=active` 没有取消到期校验。

- 原绑定 Agent `collector-multi-prod-5927d1f8`，只允许 `validation_raw`、四个Google平台及 `keyword_search`，没有借用生产Key。
- 为同Agent、同scope轮换24小时验证Key；新Key加载后 `GET /v1/collectors/me` 返回200，注册成功，连续3次受控heartbeat成功；Admin显示 `active / online`。
- 12:52 再从实际容器复验：配置与挂载文件一致、me200、3次心跳成功、负载0，四文件哈希与候选吻合。证据 `pre-cleanup-validation.jsonl`。
- 旧Key已按正式轮换流程吊销。新Key原定12月8日12:16到期，但本轮测试结束已提前回收，避免把短期验证实例留到过期后继续报401。凭据仅存忽略Git的600私密文件。

### 2. 验证实例部署与恢复

12:20正确重建原名验证容器，只替换四文件冻结源码mount及专用Key mount/env，保留原Agent、镜像、资源、网络和journal；不是整仓覆盖。新容器 `4d528986ede66e502a7988635d3095285da63e80ecfea625aa77bd68fcb4dd8a`，原容器停止并以 `-before-contract-20261207` 后缀保留。部署回执 `validation-deployment.json`。首次准备因原mount使用Mounts而非Binds被门禁拦下，未停止旧实例；补齐两种mount处理后部署成功。

真实任务暂停生效后，于12:33只重启该验证实例；同容器、同Agent重新注册，31条既有journal状态/哈希跨重启一致，原local-worker未动。Admin恢复任务后正常完成。证据 `restart-verification.json`、`control-paused-status.json`、`control-resume-final.json`。

### 3. 真实News任务及独立读回

| 验证任务 | 结果 | 可确认范围 |
| --- | --- | --- |
| `ctask_025b892ee645cdadea2af30be71f629f` | succeeded，51 collected / 51 ingested | 七日窄词有界RSS窗口；51固定版本正文文本哈希读回通过 |
| `ctask_25df116aeb11dcf7fb86a870cf2f9e97` | succeeded，0条 | since严格取上一水位前60秒；无新增窗口正常推进 |
| `ctask_eb3a8a14ca2955eec02b18f63777aa35` | 暂停→重启→恢复后succeeded，39 / 39 | 39固定版本正文文本哈希读回通过 |
| `ctask_eb27a6fdd2978a4d01485322ece98242` | failed，`google_news_feed_may_be_truncated`，100 / 100 | 宽词触顶，仅部分交付；100固定版本读回通过，不推进完整水位 |

51+39以及100均为任务交付出现/固定版本引用，不相加声称新增唯一文章。读取的是保存内容；News样本为title-only，空正文按空串哈希核对，不冒充采集了文章全文。本轮未保留这些终态任务的完整原消息用于独立复算raw/platform双哈希，不能把正文文本哈希验证升级成双载荷哈希验证。

前两轮为手动普通任务，没有同一schedule_id；不替代周期调度两轮验收。第四项原用于探测运行中取消，但普通任务Admin接口及OpenAPI只有pause/resume，没有普通cancel接口；猜测的cancel路径返回HTML404，未再次调用或改数据库伪造取消。随后任务已终态，pause不能生效。取消实测仍未完成，100条部分交付及失败历史均保留。

### 4. 负向与异步协议测试

- 真实负向5项：未授权平台403、未授权任务类型403、对象批次400、1001条超大批次413、故意无效Key401，全部符合预期。没有为制造429向中台施压。证据 `validation-negative.jsonl`。
- 独立创建并清楚命名为synthetic的临时fixture Agent，只写validation_raw，不领取任务、不访问真实来源。四平台各验证正文v1→metrics-only/null→正文v2→metrics-only/null：同canonical文档、恰2个内容版本和2个指标快照，null未覆盖标题/正文，两个固定正文版本及文本哈希吻合。
- 真正向bulk重放原metrics事件，`outbox_event_created=false`，版本和快照数量不增加。四份 `fixture-*-replay-proof.json` 与 `protocol-fixtures-replay.log` 保存证明，不把仅查既有receipt当作重放测试。
- 原验证Consumer应用没有metrics字段权限，因此其快照metrics被过滤为 `{}`。未扩权限；使用已授权Admin只读核对四来源指标值均为100、120，见 `fixture-admin-metrics-proof.json`。这只证明入库合并协议，不证明生产Google采集器已经支持异步指标抓取。

### 5. 最终生产复验与测试资源收尾

1. 本轮本地集中回归重新运行28项全部通过，见 `final-focused-tests.log`；不与既有444项重复相加。原验证候选此前10项guard、6项HTTP/SQLite及服务器原镜像6项回归结果保留。
2. 生产旧39哈希严格门禁首次失败，原因是同期另一项获授权Maps发布改变了 `middle_keyword_runtime.py`，不是本轮发布丢失。比对实际源码与r3候选确认差异限Maps可见结果完成策略，原事件身份/入库保护保留；该后续SHA与 `docs/maps-visible-completion-2026-12-07.md` 一致。未回滚、覆盖或重启该并行任务的Maps服务。
3. 新独立复验明确保留原严格门禁失败记录，仅对上述已审阅的一个精确SHA叠加后续发布基线；其余38个文件仍与本次原发布逐字节一致。六服务running、RestartCount0，六份实际挂载源码隔离smoke均通过，Web启动与生效页数仍11，四项关闭开关不变，原local-worker ID/启动时间未变。见 `current-production-verification.json`。该次Maps有1个其他在途任务，未干预，不声称全系统无在途。
4. 12:56通过真实Admin读取六个生产Agent，均 `active / online`、当时负载0，见 `production-admin-health.json`，补齐了本轮生产管理员健康观测。
5. 验证实例无在途后先在Admin停用、再于12:54有意停止容器，代码、journal及旧容器保留；之后吊销本轮临时Collector Key。临时fixture Agent也已停用并吊销Key；本轮Consumer读回Key已撤销，不修改应用原授权，不删除验证数据。再次用三把临时Key读取me均401，是**测试结束后的主动回收结果**，不是旧过期故障复发。证据 `validation-stopped.json`、`fixture-agent-disabled.json`、`validation-key-retired.json`、`temporary-keys-retired-proof.json`。下次验证应为同Agent签发同scope短期Key并显式启用，不直接启动持有已回收Key的容器。

## 未完成边界与所需外部动作

1. **Trends限流已等待后复验通过。** 初始多轮429的 code 为 live_query_concurrency_exceeded；portal/me 显示组织 live_query_max_concurrency=1。只读查本项目31个已知 Trends 查询，16可读、15不可读，未发现已知非终态，但不能据此断言应用没有其他活动查询或中台计数错误。11:47同一自测幂等键已成功建单并完成双哈希读回。本轮未扩并发、取消未知查询或确定初始占用来源。
2. **验证401阻塞已关闭。** 本轮查明旧Key过期，同Agent同scope轮换后已部署四文件补丁并完成真实任务、暂停/重启/恢复及合成异步协议验收。验证实例与临时Key现按测试生命周期主动停用/回收，不影响六个生产服务。普通任务取消仍未真实验收；不能把pause/resume或平台没有公开cancel入口说成取消已通过。
3. **来源完整性不是本次两项修复的自然结果。** Web严格发布时间未知、News热门七日RSS触顶、Trends历史窗口/稳定事件ID、Maps地点全集及第6条评论等旧缺口仍然有效。没有采购新源、伪造日期、扩大授权或用关键词成功代替指定资源验收。
4. **上线材料仍有缺项。** 六生产Agent管理员健康观测、四来源合成异步协议与重放证据已补；仍缺独立QA指定资源的延迟领取现场、全部来源连续周期两轮签字，以及真实来源的异步指标采集证据。完整适配目标仍未全部验收，不能标为已完成，也不能借fixture扩大生产能力声明。

历史审计保留当时事实，不覆盖为“原来就已修复”。最新生产结论应以本文及本轮发布哈希/原始自测记录为准。
