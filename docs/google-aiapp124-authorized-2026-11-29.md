# AIAPP-124：授权续期、真实验收与链路补丁（2026-11-29）

## 总体结论

**本轮授权已执行：站点 Key 按原 48 小时期限续期，公网鉴权恢复；域名标签链路已发布。AIAPP-124 整体仍未通过。** 一次真实公网任务验收没有取得结果，已取消并关闭本次产生的遗留平台任务。代理供应商返回明确的存储不可用错误，中台正文读取仍被拒绝；这些不是重复索要用户授权能解决的问题。

终态网站任务被重新接管的问题已完成隔离 PostgreSQL 红绿回归，并正式发布单文件修复、通过安装后验证。本轮没有开启持续采集、出版社全文或旧 Whale 上传/领取，没有购买新搜索通道，也没有用过期代理、后页结果或模拟数据凑验收。

## 1. 授权续期与公网验证

用户本轮明确允许继续授权及自动化操作。原配置为 48 小时限期，故沿用原期限，不改成永久 Key、不更换凭据、不扩大客户或管理权限：

- 仅修改应用机私有 `site-access.json` 的 `key_expires_at`，原先 UTC 2026-11-26 03:50:31，续期至 **UTC 2026-12-01 06:58:53，即新加坡时间 12 月 1 日 14:58:53**。
- 新旧配置除有效期外逐项相等；备份保存在应用机原 private 目录，权限 600。凭据不复制进本地证据、日志或发布包。
- 只重启 `google-workbench-access-1`；正确 Bearer 的真实公网 `/v1/usage` 从 401 恢复 200，缺失或错误凭据仍为 401。没有解除登录保护。
- 续期后的公网混合 Web/图片批量请求整批 410、usage 不变；历史图片 CSV/JSONL 均 200，5 条记录深比较一致。它们不发起新的 Google 搜索。

证据：`output/aiapp124-authorized-20261129/evidence/key-renewal.json`、`public-regression.json`。站点续期不改变 Marsyoo Consumer 的正文权限。

## 2. 真实公网任务未达标及原因

使用已续期的同一站点 Key，通过公网提交一笔 `US/en`、20 条 Google Web 请求，查询为 `sodium ion battery research 2026`，任务 `1cb9e2c0-28ec-4d37-a5a2-2783e9b1454d`。

- 提交 HTTP 202，0.1743 秒，仅表示受理，**不算正常 8 秒返回真实结果**。
- 90.6736 秒仍没有结果，执行真实取消接口并确认状态 cancelled。任务 `charged=0`，空间 `used` 前后均 432、`reserved=0`。这只证明本地用量没有增加，不证明中台 Credits 已退款。
- 本次 campaign 的 `serp_requests` 为零，重试码 `proxy_pool_unavailable`。90 秒不是 Google 自身响应时间：实际尚未发出 Google 请求，已被代理可用性阻塞。
- 私有缓存仍有 53 条记录，但同步时间停在 UTC 04:15:21.688096，已超两小时安全期限，fresh=0、可选 Google 出口=0。普通 worker、relay、中台运行器共享同一个 state 目录，排除了“新服务读错缓存目录”的假设。
- 普通 worker 的实际日志连续报告 `proxy sync failed profile=private status=503`，不是刷新线程没有启动。对现有供应商的一次定向请求再次返回 **HTTP 503 / `private_store_unavailable`**，主机 `proxyapi.pekpik.com`。没有修改 freshness、伪造同步时间或降级到随机/直连出口。

网站取消同步后，中台 query 为 canceled，但本地另有同一个平台 task 的 direct 状态残留 running。核对网站归属、平台 query 和无有效页 lease 后，通过原 Collector 的 fail 接口关闭本次 task，取得 task 回执；再按明确 task/query 归属收尾本地状态及其 campaign，没有清理其他任务或删除历史数据。没有据此声称真实 Credits 退款成功。

证据：`public-live.json`、`job-diagnosis.json`、`activity-diagnosis-fixed.json`、`dependencies.json`、`probe-cleanup.json`。早期诊断误读不存在的分页列 `page`，后按真实 schema 重新诊断；第一次快照因发现遗留在途任务而拒绝通过，没有删除断言掩盖它。

## 3. 域名标签链路发布

以已发布标准正文的正式版本为基线，新增 `google_serp_domains.py`，只最小修改 `middle_live_runtime.py`、`middle_direct.py`，没有上线整个实时搜索候选：

1. 网站与平台两条 Google Web 路径在构建中台消息前，为 occurrence 写入 `domain_classification`。包括 domain、35 域 UGC 版本、Tranco rank、弱站标记、榜单时间和 archive SHA。
2. 同一平台查询的多页使用一次固定快照和判定时钟，不因午夜更新给同一查询混用榜单。网站路径一次性标注合并记录，再构建分页/逐条消息。
3. 榜单缺失、陈旧或未来时点时弱站标签保持 unknown/null，而不是把所有网站判为弱站；UGC 仍来自明确的 35 域版本。News/Trends 不新增这项 Web 投影。
4. 标签进入已有固定版本 envelope 和 payload hash，重试读取已保存消息，不在旧历史结果读取时套新榜单。

发布目录：采集机 `state/aiapp124-domain-labels-20261129`；正式目标仍为 `/home/azureuser/searchflow-releases/web-live-deadline-delivery-20261119/realtime`。安装器增加固定 `domain_labels` 切片，只有新域名模块允许基线摘要为 null；目标已存在、符号链接或回退前被修改时拒绝覆盖/删除。安装失败会移除本次新增模块、恢复原文件，已有历史文件不受影响。

生产依赖 preflight 与安装后各通过 **4 项标签、10 项正文、8 项首页保护测试，共 22 项**；全部从明确的 preflight 或 `/app/realtime` 加载并核对 SHA。仅重启 middle-live，其余六个相关服务保持启动时点和重启计数不变。

UTC 07:14:23 的只读历史消息验证：最近 20 个成功 Web 首页请求共 126 条记录，126 条都有可用榜单证据、126 条绑定消息 hash 一致，其中 7 条 UGC、47 条未上榜。榜单源时间 UTC 2026-11-28 22:21:22，archive SHA `b2318720a646e6715beffde0b4c95d5e836de9f489c38fe36dfbf4e539789201`。

**这只是生产代码对真实历史记录的消息构建校验，没有对外上传，不是新采样本，也不证明标签或正文已经中台固定版本读回。** 原先独立 Tranco 日更服务保持运行，未重启或改写其启动配置。

## 4. 取消后的归属保护

本轮现场暴露：原 `DirectTasks.accept()` 只查询 queued/running 的网站任务，网站已取消后再次取得同一个平台 claim 时，看不到原归属，可能把它当独立平台任务继续执行。

修复为保留所有终态的已有网站归属：先校验 query、dataset、source 与任务能力；匹配到终态网站 job 后，向原平台 task 上报 `website_job_already_terminal`、不重试，既不新建 direct 任务，也不改写网站终态或重新采集。仍在运行的网站任务继续由网站持有；query 不匹配时拒绝，不向无关任务上报失败。Maps 分支未借机扩展改造。

新增真实隔离 PostgreSQL 用例证明：旧正式候选在取消后实际返回 accept=True，产生错误接管；修复版本返回 False，direct 行数为零，网站 cancelled 和冻结响应保留，used/reserved 均为零。不是只对 SQL 字符串做匹配。

单文件切片为 `website_owner`，候选及 manifest 在 `output/aiapp124-authorized-20261129/owner/`；正式发布路径为采集机 `state/aiapp124-website-owner-20261129`。正式 preflight 和安装后分别通过 4 项标签、10 项正文、8 项首页、3 项归属测试，共 25 项；归属测试模拟平台调用，真实 PostgreSQL 红绿回归在本地隔离环境运行，不冒充生产新增的取消任务验收。正式 `middle_direct.py` SHA-256 为 `a8286692bdc3ade348504ea81dfa5c70992e8b137cf6114d0d8bf23f8615fe0a`。

## 5. 测试、回退与剩余门槛

- 最终本地定向回归 **175 passed、57 subtests passed，0 failed、0 skipped，10.52 秒**。覆盖归属、真实 PostgreSQL、标准正文、域名、消息、平台任务、首页、查询、图片退役及安装/回退。使用隔离 `127.0.0.1:55474`，不在生产数据库运行测试。
- 标签红测试能检测缺少快照参数及未接入两条采集入口；新模块安装/回退、外部修改拒绝和半途失败恢复均有测试。中间扩大回归暴露旧测试假 project 没有 occurrences，补齐夹具字段后重跑，没有放宽真实标签逻辑。初次不带数据库配置的归属快测有 13 项明确跳过，已由上述最终无跳过回归覆盖。
- 本轮只改私有 Key 的期限，并分次发布固定白名单切片，不提交或推送 Git。没有触发公司 CI，不存在本轮公司报告链接，也不宣称全仓通过。OCR delegate 仅审查本轮增量，其他混杂工作树及历史产物逐项跳过。
- 回退先确认无在途并停止 middle-live，用最新 release 的 `install.py --release <release>/release --target <正式 realtime 目录> --rollback --apply`，再启动和核验。先回退 website_owner，再回退 domain_labels；域名回退只移除本次拥有的新模块，恢复标准正文版本，不整包恢复旧图片采集。SHA 已被别人修改时拒绝回退覆盖。
- 续期回退仅恢复 private 备份并重启访问门，会重新令该 Key 过期；不得将站点改成无验证。备份与凭据都不进入证据目录。

UTC 07:22:27 最终正式复验：最新单文件回退预检通过但未执行回退；SERP 请求仍 74,533、图片成功历史 7，网站/平台/分页在途全部 0；Web 生效 11 页、中台启动 11 页且每批 11。持续采集、出版社正文、旧 Whale 上传/领取全 false。middle-live 与独立 Tranco 均 running、OOM=false、RestartCount=0，Web/PRD 健康正常。本任务隔离 PostgreSQL 随后已停止，数据保留。

证据统一在 `output/aiapp124-authorized-20261129/`，两次发布回执分别在 `domains/receipts/`、`owner/receipts/`。最终 OCR preview 1,124 个可审项中，11 个本轮源码/脚本/文档已审，1,113 个混杂修改或生成/历史产物明确跳过；生产两个切片的增量及涉及旧测试、总需求文档的本轮修改另外逐项审查，无确认的阻断问题。这不代表全仓审查通过。

中台历史 query/results/document 均 200，固定版本 batch-get 200 但仍没有 body；独立 content 再次为 **403 / forbidden**。现有 Consumer 凭据不能自行授予正文读取权限，本轮未取得权限变更回执；用户的项目授权不会自动改变中台服务端权限。

整体未关闭项仍包括真实正常 8 秒、目标出口和最终 URL 一致、首页真实 5 秒失败与零 Credits、Top20 ≥98%、PAA/AIO/GEO、100 词和 24 小时缓存真实计费、每日 50 美元全通道硬预算、千条真实新采及标准正文/标签固定版本读回。当前代理供应商存储恢复与中台正文权限是明确的外部依赖，不能继续重复新建注定失败的任务冒充验收。
