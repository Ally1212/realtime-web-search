# AIAPP-124 更新部署与验收（2026-11-28）

后续更新（2026-11-29）：已获授权登录内部文档、取得正式契约，并发布 LiveQuery 缺 dataset 响应的兼容修复。实际固定版本正文端点仍为 403；整体未通过。最新证据及剩余条件见 `docs/google-aiapp124-contract-2026-11-29.md`，下文未登录状态属于本阶段历史记录。

## 总体结论

**已发布准入和运行器两阶段安全更新，但海外 Google 任务未完成，不能标记整体验收通过。** 本轮授权包括更新部署和自测，不等于允许绕过数据集范围、编造成本报价或把合成样本计为真实新采。

只读重拉海外 Plane，账号为李子恒-开发，工作区 `overseas`、项目 `AIAPP`；AIAPP-124 当前仍为 Todo，未改任务状态、领取或评论。任务入口：https://plane.xinzhiaigc.com/overseas/projects/35c7f2c6-02d2-41a1-9249-c72f6bfc1f96/issues/70af2349-4dbd-4890-9fd6-ed7f8696b60f 。

沿用原全目标：完成该项目全部需求、修复问题、更新部署并逐项自测；本阶段交付不替代该全目标，也未将其标记完成。

## 第一阶段实际发布范围

以线上现有代码为基线，仅替换采集机 `/home/azureuser/projects/google-workbench-backend/code/realtime/` 的三个模块：

1. `image_collection_config.py`：新增固定图片退役错误，开关不能绕过。
2. `product.py`：在创建任务和额度预留之前拒绝新图片请求，capabilities 明示新采关闭、历史保留；其他来源参数及已有流程保持原样。
3. `serp_console.py`：阻断单独/混合图片来源的新建和来源设置，禁止暂停的旧图片任务通过控制台 start/resume 恢复；历史筛选不退役。

只重启 `google-workbench-backend-web-1` 和 `google-workbench-backend-prd-1`，分别在 UTC 14:36:35、14:36:47 启动。Web 中台运行器、普通 worker、OpenSERP、News/Trends、Maps、数据库和应用机静态页面未重建或替换。原普通 Web 的 11 页深采配置不变，未开启持续采集、出版社正文或旧 Whale 上传/领取。

这不是整包候选发布，也不代表所有底层图片采集器、旧租约和中台来源 Key 已完成退役。新实时接口、预算账本、严格地区客户端和上游观测补丁仍未整体切流；不能宣称正常搜索 8 秒或中台计费已因此修好。

千条质量工具以独立命名空间部署到同一 release 的 `quality/`，不覆盖运行服务的读回模块；容器内模块加载和 `--help` 验证通过。没有执行新采或生成虚构的千条 manifest。

## 发布与回退

- 本地冻结包：`output/aiapp124-safety-20261128/`。`manifest.json` 记录实际基线和候选 SHA-256，`production-safety.patch` 是针对线上基线的最小补丁。不要用当前整个脏工作树覆盖生产。
- 服务器 release：`/home/azureuser/projects/google-workbench-backend/state/aiapp124-safety-20261128/`，目录 700；`backup/` 保存三个原模块，`install-receipt.json` 保存安装回执。
- 安装器 `scripts/install_aiapp124_safety.py` 默认只读预检；实际安装前逐文件校验基线和候选摘要、编译及备份。候选、线上或备份摘要不符时拒绝覆盖。安装器不会自行重启服务。
- 安装后执行 `--rollback` 的只读预检，确认三个线上文件仍匹配已发布摘要，备份有效，返回 `preflight_pass, mutated=false`。没有为了演示回退中断正式服务。

确需回退时，在采集机核对在途任务和当前版本后执行：

```bash
sudo python3 /home/azureuser/projects/google-workbench-backend/state/aiapp124-safety-20261128/install.py \
  --release /home/azureuser/projects/google-workbench-backend/state/aiapp124-safety-20261128 \
  --target /home/azureuser/projects/google-workbench-backend/code/realtime --rollback --apply
docker restart google-workbench-backend-web-1 google-workbench-backend-prd-1
```

随后复核两个 `/healthz` 和相应业务路径。存在其他人后续修改时，安装器会拒绝覆盖，不能强制绕过摘要校验。该工具不是跨进程或断电场景的通用事务部署系统。

## 真实线上验证

UTC 14:35 发布前确认无 queued/running 客户 job；旧 API 参数入口仍允许图片，说明此次确有运行行为变更。发布后 UTC 14:39:50 核验：

| 项目 | 实际结果 |
| --- | --- |
| Web 18093 / PRD 18096 `/healthz` | 均 HTTP 200 |
| 客户 `POST /v1/search` 新图片请求 | HTTP 410、`google_images_retired`，本次 0.0485 秒 |
| 网站 `POST /api/quick-request` 新图片请求 | HTTP 410、同一错误码，本次 0.1053 秒 |
| 同一测试账号 `/v1/usage` | 拒绝前后深比较一致；不是中台 Credits 账单验收 |
| 图片 capabilities | `new_requests_enabled=false`、`history_available=true` |
| 真实历史图片任务 | GET/JSONL/CSV 均 200；5 条记录，CSV 的 `record_json` 与 JSONL 逐条深比较一致 |
| 原图片客户 job | succeeded 7，未修改或删除 |
| SERP 请求数 | 发布前后均 74,533；未因验证新增搜索 |
| 在途客户 job | 0 |
| 持续采集、旧 Whale 上传/领取 | 均保持 false |
| 正式公网首页不带访问凭据 | HTTP 401；访问门仍存在，不冒充已完成登录后 UI 验收 |

容器内针对实际发布代码执行 7 项准入/历史保护测试通过。第一轮 HTTP 验证脚本误把响应 `error` 文案当机器错误码，且缺少网站请求的 `X-SearchFlow-Quick: 1`，因此断言失败；核对真实响应后修正测试脚本读取 `code` 并提供正式入口必需头，未放松或修改生产鉴权。表格为修正后完整重跑结果。

真实证据保存在服务器 release 的 `before.json`、`after.json`，本地副本在冻结包 `evidence/`；本地 `rollback-preflight.json` 为回退只读预检。证据只含计数、状态和耗时，不含 Key 或原始用户正文。

## 自测与发现的问题

本地 PostgreSQL/Redis 均为本任务临时回环实例，不连接生产测试库。

1. 首轮全仓：**1,915 passed、27 failed、1 skipped、1,000 subtests passed（314.95 秒）**。未隐藏失败，也没有将原先排除的 UI 断言算通过。
2. 修复 9 项相关失败：为模拟 HTTP 来源的测试补显式 synthetic 预算策略/报价，不配置生产免费价；将已失效的“图片采集成功”断言改为不得声明图片能力、不得领取和执行；保留旧历史读取。相关 75 项及 15 个子测试实际通过。
3. 新增准入回归发现控制台 `sources()` 仍可接受图片来源，已补拒绝。第二轮全仓：**1,934 passed、19 failed、1 skipped、1,011 subtests passed（320.09 秒）**；其中一项暴露新增异常文案未保留 `google_images_retired` 机器标识，随后修复。
4. 对第二轮失败集合复验：**1 passed、18 failed、144 deselected**。剩余 17 项因本地缺少旧的 `state/google-data-closure-20261106/feed-capture-freeze/worker-before-package/realtime` 历史冻结包而在 setUp 失败；另 1 项为已有工作台 UI 的 `$SEARCHFLOW_ACCESS_KEY`/`$SEARCHFLOW_API_KEY` 断言不满足。唯一 skip 原因为另一历史 reviewed artifact 不可用。未伪造归档、删除断言或修改无关 UI 来报全绿。
5. 最终当前代码相关回归：**129 passed、72 subtests passed、0 failed、0 skipped（13.91 秒）**。覆盖此次安装器、准入、质量门禁、固定版本读回、一次性源调用、Direct 分发、控制台和图片历史适配。不是全仓通过。

完整日志：`/tmp/searchflow-aiapp124-deploy-full-tests.log`、`/tmp/searchflow-aiapp124-deploy-full-final.log`、`/tmp/searchflow-aiapp124-remaining-failures.log`、`/tmp/searchflow-aiapp124-deployment-final-regression.log`。失败集合 XML 和日志副本在冻结包 `evidence/`。

仓库开始时已有大量改动，`main` 落后远端 9 提交；没有擅自提交、推送或切分支，也未整树发布。没有触发公司 CI，本轮没有公司流水线运行号或测试报告直链。

## 整体仍未通过的真实门槛

UTC 14:27 只读复核正式中台：现有 Consumer 请求 `/openapi.yaml` 返回 401；已知历史 live query 返回 200/succeeded，但 query/run 均无数据集、缓存或积分回执字段。数据库不存在候选共享预算策略表。没有把配置中的 dataset 默认补回响应、另造 Credits，或配默认免费报价。

随后对该历史结果读取一条 document 和其固定版本：HTTP 均为 200，document 有 dataset；版本请求已显式 `include_body=true`，但响应只有 version 元信息与 platform payload，version 中仍无实际正文，只有 hash、格式、大小和 char_count 等元信息。这既不证明新来源写入失败，也不能替代新版本标准正文的实际读回或千条质检。

以下各项继续保持未通过：

- 正常 US/en 的真实成功搜索 8 秒、地区与最终 URL 共同验证；既有真实样本超时，不能拿本次图片快速拒绝代替。
- 首页 CAPTCHA 5 秒失败、禁止后页替代及真实中台零 Credits/退款。
- 新实时接口的异步入库、正式范围契约与固定版本标准正文/导出闭环。
- 24h 热缓存、5/1/2 Credits 受信账单及共享 50 美元真实成本配置。
- 完整 PAA、AIO、ChatGPT Search、Perplexity、Tranco 日更和新模块生产交付。
- 全采集链图片退役，以及 `validation_raw` 至少 1,000 条真实新采 GEN-14 验收。

继续整包发布需要中台后端维护仓库或可读取的正式范围/缓存/钱包/正文读取契约、获准 staging 数据集入口，以及真实来源和成本上界依据。不需要在聊天发送密钥。拿不到这些条件时，不应切换会使现有正常搜索全部被候选门禁拒绝的整包，也不能将任务标记完成。

## 第二阶段：运行器图片退役（UTC 15:16 起）

### 修复和实际部署

进一步核查发现，第一阶段只拦网站/客户入口，正式 Web 中台运行器仍用 `source=google_images` 注册并在 Direct claim 声明 `assets/condition:other`。本阶段修复这条绕过路径，不部署实时/预算整包。

- 中台运行器冻结路径 `/home/azureuser/searchflow-releases/web-live-deadline-delivery-20261119/realtime` 替换 6 个模块：`image_collection_config.py`、`google_images.py`、`serp_worker.py`、`middle_ingest.py`、`middle_direct.py`、`middle_live_runtime.py`。注册和领取改用原 Web 的 identity/title 能力，不宣称已经生产交付标准正文；图片注册被拒绝，图片执行在绑定 campaign、来源请求和入库之前失败。
- 普通 worker 冻结路径 `/home/azureuser/projects/realtime-web-search-openserp/state/web-optimization-20261119/readiness-candidate/realtime` 只替换 `google_images.py`、`serp_worker.py`。旧单独/混合图片 campaign 在 discovery 前停止，底层图片 transport/batch 不访问来源或存储。worker 的旧包没有 `image_collection_config.py`，因此冻结适配器使用固定退役码，不向它硬塞依赖整包。
- 旧图片 Direct retry 不等原来源重试时间，直接进入明确失败上报。未绑定中台的图片 job 不申请中台预留；已绑定的 job 等待中台确认取消/终态后才本地结束。历史能力描述/任务 schema 仍可解析，不通过清空 schema 能力来破坏旧记录。没有在生产构造旧租约或中台退款数据冒充真实计费验收。
- 本地新修复还禁止专门以 `google_images` 构造的 Direct runner 领取新任务，同时保留处理已保存任务的路径。新增 `tests/test_aiapp124_image_runtime.py`、`tests/test_aiapp124_image_worker.py`；安装器增加固定 `image_runtime`/`image_worker` 两种切片白名单，未知 profile 拒绝。

部署前、停止运行器后，分别确认 queued/running 客户 job、运行 Direct、有效页 lease 均为 0。之后安装并逐文件校验，恢复原两个容器；Web/PRD、News/Trends、OpenSERP 没有再次重启。worker 在 UTC `15:16:55.753377497` 启动，中台运行器在 `15:16:59.099022952` 启动；最后观察均 running、OOM=false、restart_count=0。Web/PRD health 均 200。

发布前已核对：中台运行器启动配置 11 页/11 页每批；普通 worker 启动配置 11 页/3 页每批；生产生效设置 `web_max_pages=11`。本阶段未改这些配置，未开启自动采集、出版社正文或旧 Whale 上传/领取。

### 验证与边界

1. 针对源码的红绿回归捕获了退役专用 Direct 仍发 claim，以及图片能力声明与历史 schema 共用的问题。最终保留历史解析描述，只阻断真实注册、领取和执行，不让历史测试靠删除断言通过。
2. 冻结中台候选最终 **11 项 unittest 通过**；worker 自己的旧依赖包 **3 项通过**。此前 worker 测试入口直接导入整个新运行器测试模块，因旧包没有 `image_conditions` 失败；随后把 worker 的 3 个用例拆成独立测试模块，未改生产依赖绕过问题。
3. **正式中台容器 8 项、正式 worker 容器 3 项通过**，调用均用 Mock 隔离外部来源和任务写入，验证实际加载的已发布模块。图片 `image_result` AST 与各自原包完全相同，中台的 `image_rate_evidence` AST 也不变。
4. 新一轮全仓 **1,945 passed、18 failed、1 skipped、1,013 subtests passed（317.61 秒）**；仍是 17 项缺原 reviewed 历史产物与 1 项已有 UI 凭据表达断言。还只读核对了原采集机对应历史路径，两个发布归档 manifest 均不可用，不能从当前代码伪造原审核包。此全仓运行开始后，另增 2 个旧 job 取消/未预留用例，并拆分 worker 测试模块；最终相关回归 **199 passed、76 subtests passed、0 failed、0 skipped（13.99 秒）**，不把两次数量相加或宣称全仓全绿。
5. UTC `15:18:20` 真实 HTTP 重验：客户图片请求 410/`google_images_retired`，0.3849 秒；网站图片请求同码，0.2024 秒；测试账号 `/v1/usage` 深比较不变。真实历史图片 GET/JSONL/CSV 都为 200，5 条 `record_json` 与 JSONL 逐条深比较一致。
6. UTC `15:18:28` 后快照：SERP 请求仍为 **74,533**，图片成功历史仍 7 个，三类在途均 0，11 页设置及全部原关闭开关不变。这不是正常 SERP 8 秒、验证码 5 秒或真实 Credits 的通过证据。

此阶段覆盖这两条在用执行路径，不代表已修改中台 Collector Key 的权限范围，也未验证不存在其他项目自行调用通用 OpenSERP 图片端点。News/Trends 的独立运行器本阶段未替换，不把未操作的服务说成已重新验收。

### 产物、回退与继续条件

本地冻结产物：`output/aiapp124-runtime-retirement-20261128/`，含两个切片的 manifest、基线差异、HTTP/状态快照及测试日志。服务器 release：`/home/azureuser/projects/google-workbench-backend/state/aiapp124-runtime-retirement-20261128`，目录 700；每个切片有独立 `backup/`、`install-receipt.json`。安装后两个 `--rollback` 只读预检均为 `preflight_pass`。安装器不自行重启服务。

回退先核对/处理在途，停止这两个运行器，再分别用该 release 的 `install.py --release <release>/middle|worker --target <对应冻结路径> --rollback --apply` 恢复，核验摘要后启动原容器。备份或线上文件变化时拒绝，不强制覆盖后续修改。回退恢复的是旧执行能力，须继续保留已发布的网站图片准入拒绝，不能把回退称作图片全链退役仍成立。

公开 HTTP 读取正式说明 `https://www.marsyoo.com/internal/llms-full.txt` 返回 307 到登录页，而非契约正文。复查浏览器时原任务空间 253 已不存在；新建后台任务空间 **14** 后也确认未登录，已交用户完成授权登录，没有猜测密码或读取其他会话凭据。等待登录期间保留该页，不占用用户日常标签页。登录后优先只读核查数据集范围、缓存/钱包回执及固定版本实际正文契约；这一步仍不自动授予 staging 写入或成本报价权限。

日志：`/tmp/searchflow-aiapp124-runtime-full.log`、`/tmp/searchflow-aiapp124-runtime-final-regression.log`、`/tmp/searchflow-aiapp124-runtime-frozen-final.log`、`/tmp/searchflow-aiapp124-worker-frozen-tests.log`、`/tmp/searchflow-aiapp124-runtime-production-tests.log`、`/tmp/searchflow-aiapp124-worker-production-tests.log`。未触发公司 CI，没有公司测试报告直链；未提交或推送 Git。
