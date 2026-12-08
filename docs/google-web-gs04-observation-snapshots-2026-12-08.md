# GS-04：固定内容版本与独立观察快照（2026-12-08）

## 用户能怎样理解

同一个链接的摘要没变，可以继续引用同一个内容版本；但不同任务看到它的记录，需要各自的观察快照。交付成功必须同时证明：指定版本的摘要能读回，以及本次任务对应的完整观察快照能读回。不能把“又收到一次上传”当成“保存了本轮全部信息”。

**本次采集器侧修复已完成并发布，小范围真实验收通过。** 独立快照路径已于 13:13 安全发布；两个独立新任务、同一订阅两轮积压续交付、同 URL 真实摘要变化的归档读回及实际 CSV/JSONL 导出均已验证。后两轮真实覆盖不完整，保留 partial，不称全部采满。历史失败任务不改成成功。前置记录见 `google-web-gs04-summary-production-2026-12-08.md`。

## 最新契约依据

本轮于 2026-12-08 读取官方索引，再读取 ingest、ingest-preflight、collection-modes、readiness-reference、OpenAPI 及 troubleshooting，均 HTTP 200，非登录页，禁止跨域转发 Bearer。snapshot 仍为 `b9cf17b8c442948d6c5c0c995e0fcb01feb520dd6cb2a376a008cea728d584ec`。文档令牌仅用于读文档。

- `metrics.snapshot_at` 配合 `metrics.platform_metrics` 可以写历史指标快照；平台指标扩展是 JSON 对象，不借用点赞、播放等不相关指标。
- 本实现只在来源实际给出时保存 page、position、rank_absolute，并在 `searchflow_observation` 命名空间保留完整观察、原始来源与 discovery；没有凭空生成排名或摘要。
- `/v1/snapshots` 可按来源名和时间窗分页读取；每条含 document/version、snapshot ID、来源事件键及指标对象。
- 只推送的采集器可以不绑定调度任务；但不能伪造任务，不能用独立推送冒充调度任务完成。

## 已实现的采集器行为

1. `web_discovery_snapshot.py` 为新规划的 Web link_discovery 消息附加观察快照，保留原摘要、URL 和内容身份。新快照事件使用独立、稳定的来源名和事件键；消息规划落盘后，重试继续使用原消息。
2. 开关默认关闭，可由 `SEARCHFLOW_WEB_OBSERVATION_SNAPSHOTS_ENABLED` 显式覆盖，或由受限本机文件 `/app/state/private/web-observation-snapshots.json` 的 `version=1, enabled` 配置。仅支持 Google Web link_discovery；不扩大 News、Trends、Maps 或网页全文抓取范围。
3. 新消息声明实际 metrics 能力。共享 Agent 的长期注册可增加 metrics，但实时查询的领取能力不因此增加，避免领取不能实现的实时指标任务。
4. 完成前验证指定内容版本的真实 body，再从准确时间窗读取对应观察快照。严格核对数据集、平台、文档、内容版本、来源名、事件键、完整观察指标及原始精度时间；不读 latest，不用当前文档 metadata 重建本轮结果。
5. 任务结果增加 `link_discovery.observation_snapshots`，保留 document/version/snapshot ID/time。原无快照消息仍走原来的固定版本完整 payload/raw-hash 校验，旧失败项不被就地换键、改消息或放宽判定。
6. 独立 CSV/JSONL 导出支持快照清单，重新从中台读快照，而不是仅复制本地日志。同一内容在同一 scope 的不同快照可分别导出；重复引用同一快照仍拒绝。

### 实际接口兼容性与证据边界

本次真实响应的快照 `payload_hash/content_hash` 为空，外层 `snapshot_at` 只显示毫秒；但指标对象中的 `snapshot_at` 和完整 `platform_metrics` 保留原始内容。本实现不把空字符串称为哈希校验通过：完整指标对象与原出站对象必须精确相等，其中包括原 source.payload_hash、任务、scope、摘要、原始 discovery 和精确观察时间。若返回了非空但不同的 payload_hash，仍拒绝；外层时间仅接受原时间或其毫秒序列化，内部精确时间仍须匹配。

这是新增“固定内容 + 独立观察快照”的交付方式，不是把旧版本 raw_payload_hash 的错配判成匹配。证据明确区分 `transport_payload_hash_present` 与全量观察逐项匹配。

## 真实样本与失败记录

本轮复用原两条真实 Google 观察，来源实际文本均为 `No information is available for this page.`；不能称为有效网页全文、高信息量摘要，或真实摘要变更对照。

1. 初次携带原失败任务的 collection_task_id 补报，预检通过，但正式入口返回 HTTP 403 `ingest_forbidden`；增加响应诊断后，对同一原事件再次确认，未换键隐藏该失败。后台只读核验原任务均 failed、leased_by 为空，符合已经没有有效原任务租约的情况；未取得服务端更细的拒绝原因，不能把这一推断当成已确认源码结论。
2. 随后按独立归档补报语义创建两个**明确不同于原任务上传**的事件：来源 `searchflow.google_search.link_discovery.archive_snapshots`，不伪装当前任务租约，在观察对象内保留原任务及事件来源。两个事件均 accepted。原任务失败历史完全不变，独立归档成功不冒充原任务完成。
3. 两个归档事件仍引用文档 `doc_77695b8fefe1a3911eacc06c843ee349`、内容版本 `ver_b603506fd11490d9b3c8360bb50ecbef`，没有通过改正文或随机内容身份制造新版本。分别获得快照：
   - 首轮：`snap_18e55bce96308179e209237872cc5216`。
   - 第二轮：`snap_4ab176de2ee37bebb17d978768a2c659`。
4. 正式 Consumer Key 与候选正式 reader 从官方时间窗接口读回，两条观察的完整字段、摘要 body、各自任务及来源均匹配。真实 CSV 和 JSONL 逐项比较通过，文件为证据目录的 `observations.csv`、`observations.jsonl`。
5. 使用完全相同的两个归档消息重放，HTTP 200，均 `outbox_event_created=false`，之后仍为原两个快照 ID，没有新增快照；不以 queued 本身作为完成证据。
6. 上述归档与重放阶段没有新搜索，来源请求保持 76128，原 12 个可见 Web 订阅均 paused，在途 0。随后 13:00 出现另一条非本次创建的 OpenAI publication 任务及新订阅，发布门禁据此阻止重启；不能把此后全局新增请求归因于本次归档，也不能为排空擅自暂停或取消该任务。

## 验证与发布记录

- 本地实现最初相关检查含 PostgreSQL：151 passed、88 subtests；后续移除导入测试类导致的重复收集，并补了分页检查。
- 新鲜生产冻结候选的 6 文件定向检查：153 passed、87 subtests、1 deselected、0 skipped。排除项是未修改冻结原件同样复现的 News retry_after 接口不兼容，不是本次回归引入；保留原始失败日志，不称完整检查全绿。
- 同生产镜像、断网、无凭据、只读挂载：150 unittest cases passed、0 skipped。数据库相关项由前述独立 UTF-8 PostgreSQL 实际执行，不用断网镜像结果替代数据库测试。
- OCR delegate 取得范围和规则，当前代理审查 8 个本功能文件，无剩余已确认阻断代码问题；无子代理。与本功能无关的已有工作区改动未纳入发布。
- 第一次发布尝试在写入 root 管理的开关目录时被文件权限拒绝，已自动恢复原 5 文件、撤回新 helper 并重启原服务，异常重启数仍 0。原备份保留于发布目录 `backup/`。没有放宽私密目录权限。
- 第二次在变更前检查受限 sudo 写入能力，但检测到非本次创建的在途任务，因此在停服务前拒绝发布。只读等待排空，不修改该任务或订阅。

发布目标目录为 `/home/azureuser/searchflow-releases/gs04-observation-snapshots-20261208/`；候选基于实际挂载代码生成，仅含 6 个运行时文件差异。

### 13:13 安全发布与后续验收

1. 13:12 再次读取官方索引、collection-modes、ingest 与 OpenAPI，均 HTTP 200、非登录页、不跟随跳转，snapshot 仍为 `b9cf17b8c442948d6c5c0c995e0fcb01feb520dd6cb2a376a008cea728d584ec`，四份响应哈希与上一轮相同。读取清单为 `docs-resume/manifest.json`。
2. 外部在途任务自然退出后，发布门禁确认 active=0。13:13:56（新加坡时间）停启同一 `searchflow-middle-live-1` 容器，成功注册，异常重启数仍 0，六文件 SHA 与已验证候选一致；原任务 journal、其他 137 个运行容器的身份及启动时间不变。continuous/body 保持 false，数据库/启动/批次页数仍 11，独立快照能力启用。回执为 `resume-deployment.json`，备份为服务器发布目录的 `backup-attempt-2/`。
3. 复跑实际发布候选的定向检查：153 passed、87 subtests、1 deselected、0 skipped，日志为 `resume-frozen-exact-tests.log`。最初用不完整节点路径排除既有 News 用例未生效，实际得到 1 failed、153 passed；原始 `resume-frozen-tests.log` 保留，不将它报为通过。后续使用明确的用例名过滤，仍仅排除同一个已在原件复现的问题。
4. 将原拟定的周期验收改为官方 `mode=once`：最多一个普通异步任务、max_items=1、max_attempts=1、无 next_run_at/周期调度，不要求或修改外部订阅的状态。13:16 创建 `cspec_509a334dfafd2cff23648f55fefb1814`，任务 `ctask_de5568c0ecb43c68740e6812c68d57a7`；订阅创建即 paused，浏览器已确认 Run once / Dispatched; no recurrence。
5. 首次验收观察程序在读取任务状态时遇到 HTTP 429，程序按失败退出；当时业务任务仍 running，不能把观察程序失败说成任务失败。保留 `acceptance-live.jsonl` 和 `acceptance-first-summary.json`。随后为只读 GET 增加遵守 Retry-After 的有界退避，POST 不自动重放；9 项脚本保护测试通过，退避用例修复前的失败日志同样保留。
6. 通过 `--observe-existing` 只读继续跟踪同一任务，不重新创建、不取消、不篡改终态。Google 来源扫描中已见 CAPTCHA/退避，保持真实缺页和 partial 判定，不为验收降低 11 页或伪造完整覆盖。正式任务是否成功仍须以终态、指定版本正文和独立快照精确读回证据为准。

### 首轮正式新任务：完整交付通过

13:29:16（新加坡时间）任务 `ctask_de5568c0ecb43c68740e6812c68d57a7` 终态 succeeded，delivery_status=complete，collected/ingested=1、duplicate=0，partial=false。配置的 11 页均实际保存，missing_pages/unresolved_targets/unverified_observations 均 0；搜索快照含 100 条页面观察。这里只交付 max_items 限定的 1 条，另有 85 条规范化候选保存在后续游标中，不能称 100 条都已交付或 Google 全网已穷尽。

- 来源链接：`https://developers.openai.com/api/reference/python/`，标题 `OpenAI Python API library`。
- 原始 Google 摘要：`Documentation. The REST API documentation can be found on platform.openai.com. The full API of this library can be found in api.md. Installation. # install ...Read more`。明确是搜索摘要，不是网页全文，发布日期仍 unknown/null。
- 文档 `doc_2a5c8d34f5240f9e9639005f5dbd5781`，固定内容版本 `ver_1b79ccbe28dc6fa26972f04a32a08fc4`，独立观察快照 `snap_5912118597e5441e97d97f4c3321203b`。
- 真实 accepted 回执和本地持久化出站消息哈希一致；从已保存 Google 页面重建的完整消息与真实出站对象完全相同。正式 Consumer 重新读回指定版本正文及对应快照，content_match/observation_match 均 true，完整观察指标的预期与实际 canonical hash 相同。transport_payload_hash_present 仍 false，没有宣称空的传输哈希通过校验。
- 当前导出器重新从中台读固定版本和快照，真实 CSV/JSONL 与验证后的字段逐项一致。文件在证据目录 `acceptance-run/observations.csv`、`acceptance-run/observations.jsonl`；清单和导出核验分别为 `export-manifest.json`、`export-proof.json`。
- 已登录浏览器的中台 Data browser 显示同一任务 Completed、对应文档 Stored，打开详情可读到相同标题及完整搜索摘要。首次独立数据页加载报错后，单次只读重试成功；页面当前没有本轮 CSV/JSONL 下载控件，因此上述导出是正式 API + 项目脚本的实际文件验收，不称浏览器下载通过。页面通用 Published 列显示存储时刻；本项目仍坚持来源发布日期未知，不用该显示反推网页出版时间。
- 浏览器证据为 `browser-first-proof.json`，任务完整证据为 `acceptance-run/recovery-*.json`；首次观察程序的 429 失败原件保持不变。临时本机 PostgreSQL 在复跑测试结束后已停止，数据库文件保留。

### 第二个独立一次性任务

在首轮终态、固定版本/快照和导出全部验证后，13:32 再创建同关键词、同上限的独立 mode=once 订阅 `cspec_a5db0f8e3f17df16d1d6aedbb8a4ba53`，任务 `ctask_94a2d715bf70902da8d640676e62298a`，创建即 paused、不循环。仅用于补验内容身份/版本复用时的独立任务观察；不恢复原订阅，不冒充同一监测计划的跨期排名对照。结果以 `second-round.jsonl` 和后续读回证据为准。

13:41 第二任务 succeeded，delivery_status=complete，collected/ingested=1，partial=false，11 页完整、缺页/未解析目标/未验证观察均 0；从来源页重建消息、固定摘要及完整观察快照均精确匹配。它实际选择了另一个 URL，对应 `doc_e66858e25a2bb5c6824a95d0e57dd71c`、`ver_dc6041a517b23ce1a83a7688e987700d`、`snap_9f9bdc847c155d0ea6ce7439c72d9836`。因此这两次新任务证明真实完整交付，但不能据此声称同一 URL 的摘要不变对照或同一订阅的游标续交付已验证。

### 同 URL 的真实摘要变化：独立归档验证通过

两次新任务的实际 Google 来源快照共有 26 个规范 URL；去重选择各自最早观察后，找到可用的摘要变化样本。没有追加搜索，也没有人工改写摘要。

选择 `https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses`，由实际生产 `SourceScanner.discovered_links` 从两轮已保存页面恢复候选。每份消息由当前 build_message 与 with_observation_snapshot 生成，按独立归档语义提交；received_at 是本次归档生成时间，first_observed_at 是真实来源页的原观察时间。没有冒称这些未被 max_items 选中的候选曾在原任务中完成上传，归档结果不增加原任务的交付数。

| 观察 | 原观察时间（UTC） | 指定内容版本 | 独立快照 |
| --- | --- | --- | --- |
| 第一份真实摘要 | 2026-12-08T05:24:48.579545+00:00 | `ver_26feb18216958b1b2e880fb06369be81` | `snap_133322b0c0de4c886b3251a1d3f24cd7` |
| 第二份真实摘要 | 2026-12-08T05:33:11.359862+00:00 | `ver_3076c4a311ab6aa16e7e6e9d73cc6e4a` | `snap_1dd90f129b02aa6df1057f7984ec76e6` |

两份仍是同一个稳定内容身份，实际文档均为 `doc_a477ad209d24f2a001923805265e35f6`。本次实际获得两个不同内容版本，分别精确读回对应摘要及完整观察；第二份提交后再次读取第一份，旧摘要及快照保持不变。原两个任务均仍 succeeded，持久化状态全量 hash 未变。CSV/JSONL 逐字段回读比较通过。

这证明真实 Google 摘要变化样本的正式 ingest → 固定版本/快照 → 导出路径；不是每次上传必定新版本的承诺，也不是又增加两次成功调度任务。完整消息、回执、前后读回及导出文件在 `changed-summary-archive/`。

### 同一订阅的两轮续交付

前两次独立 once 任务不能替代同一 scope 的持久游标验收。因此另建独立受限验收订阅 `cspec_81191dcd3902605de156a56b7ef2c710`：600 秒、每轮最多 1 条、max_attempts=1，观察到第二个任务即暂停，最多规划两轮。只操作这一测试订阅，不开启全局持续供给、正文或旧领取/上传，不改变其他用户订阅。首任务为 `ctask_f8bf169f30d57a5853108b78629cfc58`，后续结果记录在 `subscription-rounds.jsonl`。

该脚本已先通过 4 项保护检查：仅创建一次、只暂停自己的订阅、失败也暂停、不接受重复规范链接或错误游标。另一个 once/只读退避脚本最终通过 11 项保护检查，支持秒数及 HTTP 日期 Retry-After，超出等待预算时失败而不提前重试。

两轮终态与正式指定版本/快照读回均通过，第二个任务为 `ctask_6dd7243803061f8ce181d10c17e76614`。13:55:57 观察到第二任务已派发后立即暂停订阅，13:56:02 第二任务完成，最终恰好两轮，没有第三轮。

- 两轮各交付一个不同的规范 URL、各一个固定内容版本和独立观察快照；scope 相同，第二轮输入游标明确引用第一轮，积压从 70 减至 69，没有重复交付。
- 第一轮实际遇到 Google CAPTCHA，第 10/11 页未确认。两轮均为 `delivery_status=partial`、`partial=true`、`scope_complete=false`、`checkpoint_advanced=false`；高水位均保持 `2026-12-08T05:35:26.57269531Z`，watermark_basis=unchanged_coverage_watermark。没有把成功任务状态解释成完整覆盖。
- 第二轮 `reused_snapshot=true`、snapshot_task_id 指向第一轮，保留原 `first_observed_at`，不称一次新搜索；扫描进度和缺页原因仍保留。此轮只续交付已保存积压，不声称自动补齐第 10/11 页。
- 第一轮实际复用首个 once 任务的同一文档 `doc_2a5c8d34f5240f9e9639005f5dbd5781` 和同一内容版本 `ver_1b79ccbe28dc6fa26972f04a32a08fc4`，但新快照为 `snap_51bb6b5b619a1f9550231fbc01d21c60`，而非旧 `snap_5912118597e5441e97d97f4c3321203b`。两份真实搜索摘要相同，任务和完整观察各自精确匹配。这补上了真实新任务复用内容版本时的独立快照验证，不再仅有旧低信息量文本的归档证据。
- 第二轮交付 `doc_80d9ef83f6dec206c307f7a16e327c7a`、`ver_b6d3846f07c12664eaff2a161c0b702d`、`snap_c7d4d5b315559eeedebedb4ac51a4a4a`，正文与该轮完整观察均精确匹配。

完整证据为 `subscription-run/summary.json`，精简核验为 `subscription-summary-compact.json`。本轮由真实来源触发了“缺页但可见结果已确认”的部分交付分支，不仅是受控回归。

## 最终验收与安全收尾

| 本次要求 | 实际结果 |
| --- | --- |
| 真实摘要作为文本、明确非全文、稳定内容身份 | 已发布并真实读回；所有导出 published_at 均为 null/CSV 空值 |
| 摘要不变、内容版本复用、本轮观察独立保存 | 正式新任务复用同一文档/版本，两个不同快照分别精确匹配 |
| 真实摘要变化、旧版本仍可读 | 两次真实 Google 页面中的同一规范 URL，独立归档取得两个不同版本，第二次写入后旧版和旧快照保持不变 |
| 同一订阅游标、积压续交付和规范链接去重 | 两轮 succeeded，各 1 条，游标/scope/原观察时间逐项核对，重复链接 0，第二轮明确 reused_snapshot |
| 缺页不伪装完整覆盖/水位 | 真实缺第 10/11 页，partial 与 scope_complete/checkpoint_advanced 诚实保留，高水位不推进 |
| 真实文件导出一致 | 四个正式成功任务重新从中台读回，四条 CSV/JSONL 全字段深比较通过；归档样本另存，不混算任务交付 |
| 浏览器可见性 | 中台页面首任务 Completed、文档 Stored，详情摘要一致；没有宣称不存在的 CSV/JSONL 页面下载入口通过 |
| 回归与审查 | 冻结候选 153 passed、87 subtests、1 个既有 News 用例排除；15 项验收脚本保护测试通过；本功能 8/8 代码与测试复查，无剩余已确认阻断问题 |

四个正式任务的最终导出为 `final-exports/observations.csv`、`final-exports/observations.jsonl`，任务、版本、快照及完整出站对象清单为 `final-exports/export-manifest.json`。它们来自正式中台的指定版本与独立快照，不是从本地 SERP 日志复制后标记为已交付。

13:57 的最终只读核验确认：本次三个测试订阅全部 paused，任务数分别 1/1/2，四任务均 succeeded，Web 在途 0；旧两条失败任务仍 failed。continuous/body/旧 uploads/claims 均 false，数据库/启动/批次页数仍 11，六个实际挂载文件 SHA 与发布候选一致。13:59 再次检查目标容器运行正常，启动时间仍 13:13:56，异常重启数 0。未修改外部订阅；此前外部订阅的后续调度不属于本次验收或停止范围。

临时本机 PostgreSQL 已停止；本轮浏览器任务空间 56 已结束，仅关闭本轮创建的页面。没有 Git 提交或新分支，没有覆盖无关脏变更，也没有部署 News/Maps/Trends 的其他实现。

### 范围边界

本次完成的是 Google Web link_discovery 的摘要内容、独立观察保存与交付判定修复，不代表 GS-01～GS-04 全项目、其他平台、任意页面下载、长期稳定性或 SLA 全部验收。快照传输 hash 为空这一接口事实仍明确保留，不能称传输 hash 校验通过；本次验证的是指定正文与全量观察指标精确一致。全局持续供给、网页全文、旧 Whale 上传/领取不在本轮恢复范围。

所有脚本、首次失败、只读核验、归档回执、固定版本/快照响应、真实重放、导出和发布证据保存在 `output/gs04-observation-snapshot-20261208/`。禁止随意重跑创建验收订阅的脚本。
