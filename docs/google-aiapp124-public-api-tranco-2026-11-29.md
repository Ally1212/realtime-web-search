# AIAPP-124：公开 API 契约与 Tranco 日更（2026-11-29）

## 总体结论

本轮继续修复海外 Google 项目，定位了站点 Key 过期，修正公开图片新采契约，并独立部署 Tranco 榜单刷新。**AIAPP-124 整体仍未通过验收**；没有将文档修复、榜单下载或本地测试充当正常 SERP、真实 Credits、固定版本标准正文或千条新采验收。

上阶段中台契约修复与正文权限证据见 `docs/google-aiapp124-contract-2026-11-29.md`。完整需求与历史实现见 `docs/google-aiapp124-implementation.md`。

## 1. 站点 Key：匹配正式配置，但已过期

用户确认凭据属于 `https://google.veilo.dev` 后，仅用其调用一次只读 `GET /v1/usage`，实际返回 401。随后将凭据摘要与正式站点配置在远端比较，确认匹配同一把站点 Key，且演示数据 API 配置也关联它，并非用户给错系统。

- 正式配置有效期：UTC **2026-11-26 03:50:31**，即新加坡时间 **11 月 26 日 11:50:31**。
- UTC 2026-11-29 04:30:33 核验时已过期；此前配置为 48 小时限期。
- 未延长有效期、换 Key、扩大权限或修改访问门；凭据未写入发布包、日志、文档或仓库。
- 证据：`output/aiapp124-external-20261129/evidence/key-initial.json`、`output/aiapp124-external-20261129/evidence/key-diagnosis.json`。

因此公网带该 Key 的真实搜索验证仍依赖明确的续期授权；不需要用户重复发送同一 Key。它与 Marsyoo Consumer 的权限是两套独立授权，续期不能解决标准正文读取的 403。

## 2. 公开 API 图片契约

实际公网 `/v1/docs` 和 `/v1/openapi.json?catalog=data` 原先仍宣称图片新采可用，`api_guide.extend_contract()` 还会重新把 `google_images` 加入新建请求枚举，覆盖基础 schema 的退役修改。运行时却已明确返回 410，构成真实契约漂移。

以服务器正在运行的 `api_guide.py`、`api-guide.md` 为基线，最小修改以下内容：

1. 单条、批量新建请求枚举排除 `google_images`，两入口均明确 `410 google_images_retired`、整笔或整批拒绝且不预留搜索额度。
2. 410 示例与 schema 对齐实际 HTTP 错误字段 `code`、`error`、`request_id`，不再描述成 `message`。
3. 保留历史图片筛选、读取与导出，以及原 17 个数据工作流接口。
4. 指南明确“新采退役、已存图片保留”；没有把本地尚未上线的实时 SERP、预算等候选说明一起发布。

最终发布目录为采集机 `/home/azureuser/projects/google-workbench-backend/state/aiapp124-external-20261129-r3`，只安装到 `/home/azureuser/projects/google-workbench-backend/code/realtime` 的两个文档模块，采用固定 `public_contract` 白名单切片、摘要 CAS、备份、安装回执与只读回退预检。安装器仅编译 Python，Markdown 必须为非空 UTF-8，损坏内容或线上摘要漂移均在备份/替换前拒绝。

首次发布检查错误地请求 `/health`，404 后自动回退并恢复服务；随后修正为实际 `/healthz`。中间 r2 已修正来源说明，复查又发现新增 410 schema 的字段与运行时不符，因此通过红绿回归补正并发布 r3。以上失败与中间版本均保留证据，不以第一次尝试冒充最终成功。

本轮公开契约发布仅停止并恢复 Web/PRD，没有重启中台运行器或其他原采集服务；不承诺零停机。各次发布前后都检查无在途、业务快照与其他五个原服务不变。详细回执、摘要和测试见 `output/aiapp124-external-20261129/`。

## 3. Tranco 日更与真实榜单兼容

独立 Compose 项目 `searchflow-tranco`，容器 `searchflow-tranco-tranco-refresh-1`，冻结目录 `/home/azureuser/searchflow-releases/tranco-20261129-r2`。不启动主 Compose，不加载搜索凭据、数据库配置或旧采集运行器。

- 使用服务器已有镜像 ID `sha256:4947b1c14809a89a079273ae07badfbbee4de02d8f9cf884591e9245b34ce482`，`pull_policy=never`，不重新拉取/构建。
- 非 root、只读根目录、无 capabilities、禁止提权，限制 256MB / 0.25 CPU / 32 PID，无公网端口；只挂载冻结模块和专用榜单目录。
- 榜单写入 `/home/azureuser/projects/realtime-web-search-openserp/state/google-serp/tranco-top100k.json`，即现有中台运行器的共享 state 路径。文件由刷新用户持有，原服务未因此重启。
- 启动即刷新，随后每天 UTC 00:05（新加坡 08:05）刷新；失败每 15 分钟重试，保留旧快照。源时间超过 48 小时仍标 stale/unknown，不假装新鲜。配置为 `restart: unless-stopped`；只做了容器重启验证，没有重启整台服务器或观察完整一天周期。

首次真实下载发现官方榜单含 `_wildcard_.ph`（6169）、`_wildcard_.com.ph`（45860）两条非主机名占位记录，旧严格域名校验会令整份榜单失败。已增加精确白名单，仅在**源榜单解析**中保留这两条原排名，并在快照中记录 `non_hostname_entries`；普通 URL/域名校验依然拒绝它们，未知下划线条目仍拒绝，也不会把其排名继承给普通 `.ph` 网站。

因此本次真实榜单是 **100,000 个完整排名条目、99,998 个正常域名、2 个占位条目**，没有删除占位后补造两个域名，也没有重排来源名次。

实际下载来源：`https://tranco-list.eu/top-1m.csv.zip`，源时间 UTC **2026-11-28 22:21:22**，归档 SHA-256 `b2318720a646e6715beffde0b4c95d5e836de9f489c38fe36dfbf4e539789201`。本次 `google.com` 排名 1、`reddit.com` 排名 112；35 域 UGC 表和仿冒后缀拒绝检查通过。启动后容器达到 healthy，容器重启后同一快照仍可读；Tranco 部署前后七个原服务及业务快照不变。

**边界：这里只发布了独立榜单刷新与源兼容，不代表生产搜索结果已附带该版本标签，不代表相关标签已经中台固定版本读回，也不是完整地区与模块阶段验收。**

## 验证与回退

1. 本地最终定向回归：**49 passed、20 subtests passed，0 failed、0 skipped，0.63 秒**。含公开单条/批量 schema、17 路由/历史保留、固定切片安装/回退、损坏 Markdown 与摘要漂移拒绝、图片运行时保护、Tranco 占位、快照元数据篡改、每日 UTC 00:05 和 15 分钟重试。外部来源在单测中有模拟，合成排名测试不是业务质量样本。
2. 契约候选在 Web/PRD 真实依赖环境分别运行 4 项测试；正式安装后再分别运行相同 4 项。公开契约与 Tranco 的原始失败、修复后回归均有日志。公开文档另用真实公网 HTTP 检查；图片拒绝与历史 CSV/JSONL 深比较通过内部正式 HTTP 执行，不冒充过期 Key 的公网鉴权验收。
3. 没有触发公司 CI，因此没有公司测试报告链接；没有重新运行全仓测试，不宣称已解决前阶段记录的全仓失败。没有提交、推送或整树上线。
4. 文档回退：先停 Web/PRD、确认无在途，再用对应 release 的 `install.py --release <release>/public --target <正式 realtime 目录> --rollback --apply`，随后恢复服务和健康检查。r3 回退恢复 r2 文档，不会重新启用图片运行时新采；摘要有他人修改时必须拒绝覆盖。
5. 榜单回退：使用该冻结目录的 `.env` 和 `compose.yaml`，以项目名 `searchflow-tranco` 停止 `tranco-refresh`，保留快照和证据；不停止原搜索服务、不删除任何历史业务数据。陈旧快照仍按 unknown 处理。

## 最终现场复验

- UTC 04:54:31 公网指南与 data OpenAPI 均 200；17 个接口、两种提交的图片退役 schema 和历史图片来源枚举检查通过。指南 SHA-256 为 `970d26b6a39c8946d4b753e616c41664233040a778a12f23de265484dd9e02b4`，正式 `api_guide.py` 为 `1c6d775a8f5b6149e0e458c7ffa5bcb2e38f0eebdab470daab8a76a964caf05d`。
- UTC 04:54:36 正式内部 HTTP 的单条、网站快速请求、混合 Web/图片批量提交均为 410；前后本地 usage 不变。历史图片读取、CSV、JSONL 均 200，5 条原始记录与导出深比较一致。这不是中台 Credits 的退款凭据。
- UTC 04:55:38 最终业务快照仍为 SERP 请求 74,533、图片成功历史 7、三类在途均 0；持续采集、出版社正文、旧 Whale 上传/领取均 false，生效 11 页、中台启动 11 页/每批 11 不变。
- 中台原运行器实际能读到共享榜单文件。重启后的新一次刷新时间为 UTC 04:51:45.652183，晚于首次 04:51:04.992191；容器 healthy、非 root、只读根、无公网端口和重启策略均经实际 inspect 核验。模块 SHA-256 为 `615dffe81a81fcf79cbf2c5fa24721bb69dd7ab8f214506fc1ce884bf7fe1f0a`，冻结 Compose 为 `439d091fb4b64a9392caec6d6ac2a753404dc86405362cc60ac6870b179263c6`。
- OCR delegate preview/rule 后由当前模型审查本轮 14 个规范源文件/脚本/文档，另检查两处历史文档新增链接；其余工作树不在本轮范围。1017 个 preview 可审项中 9 个已审、1008 个明确跳过，另 5 个被默认过滤的本轮文件补充人工审查。不是全工作树审查。清单见 `output/aiapp124-external-20261129/evidence/review-checklist.json`。

## 尚未关闭的验收门槛

站点 Key 续期需要明确授权；中台固定版本标准正文上一阶段实测 403，尚无权限已修复的证据。两者不能互相替代。

正常 US/en 真实 SERP 8 秒、首页验证码 5 秒且真实零 Credits、Top20 标准正文完整率、完整 PAA/AIO/GEO、100 词 batch/24h 缓存真实计费、全通道 50 美元硬预算与真实千条新采仍按原任务验收。本轮没有绕过验证码、采购来源、编造免费成本或账单，也没有为测试开启持续搜索、出版社正文、旧 Whale 上传/领取。普通深采 11 页要求不变。
