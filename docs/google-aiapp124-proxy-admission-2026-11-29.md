# AIAPP-124：代理库存预检与未知提交保护（2026-11-29）

## 本轮范围

继续推进 Google 项目，针对上一轮真实公网请求等待 90 秒、实际尚未发出 Google 请求的问题增加最小保护。**这是故障路径优化，不是正常搜索 8 秒、验证码 5 秒或真实中台账单验收完成。**

UTC 07:26:45 生产只读复查：请求数 74,533，网站、平台、有效分页 lease 在途均为 0；持续采集、出版社正文、旧 Whale 上传和领取全部关闭，生效 Web 11 页。独立中台正文接口仍为 403；query、results、document、固定版本 batch-get 仍为 200，但没有 body。

UTC 07:28:46 代理供应商再次返回 HTTP 503。本轮响应没有提取到可确认的细分错误码，不能把上一轮的 `private_store_unavailable` 自动当成本轮响应内容。共享库存 53 条，同步时间 UTC 04:15:21.688096，fresh=0、usable=false。没有修改两小时安全期限、使用过期代理或降级直连。

## 实现与边界

1. 在采集机的 `LiveRunner.advance()`、创建中台查询之前，读取同机共享 `ProxyCache.stats()`。仅 Google Web、尚未提交中台且尚无已采快照的请求受此门槛约束。没有让网页机读取自己的本地缓存来推测采集机状态。
2. 缺失、损坏、条目过期或同步过期的库存提前失败，状态为 `proxy_pool_unavailable`、`credit_reservation=not_requested`。沿用 `ProductStore.finish()` 的事务锁释放本地额度，不创建 campaign，不注册或创建中台查询。重复处理不重复释放配额。
3. 仅判断库存有效性，不把进程内冷却当作没有库存，不选择代理、不探测出口、不分配或预占搜索槽。库存有效不代表目标地区已验证，也不代表 Google 必定成功。地区仍须由后续真实链路验证。
4. 实际发出中台创建请求前，先持久化 `middle_submission_started`。如果响应丢失、结果未知，后续即使库存过期，也必须用原账户和幂等键继续确认，不能直接标记未提交或冒充退费。已绑定中台 query、已经采好的快照和非 Web 来源不被新预检误杀。
5. 这不是平台直接分发任务的 Credits 准入控制；那些任务已经由外部平台创建。也没有上线整个实时 API、共享预算或 GEO 候选。

## 红绿与隔离验证

- 原正式基线面对缺失/损坏/过期库存仍调用中台创建接口，新增用例首次为 5 failed、6 passed；补丁后这些用例通过。
- 复查发现未知提交边界，追加回归：第一版未持久化提交意图，测试失败；r2 先保存意图，再请求中台。以真实发布候选运行隔离 PostgreSQL，两项用例完成红绿验证：空库存释放本地额度至 used=0/reserved=0；未知提交持久化、原身份确认后仍保留真实在途 reserved=1，不假装退款。
- 最终本地相关回归 **239 passed、65 subtests passed，0 failed、0 skipped，11.75 秒**。使用独立 `127.0.0.1:55474`，不在生产数据库运行测试。另有直接加载最终发布候选的上述 2 项真实 PostgreSQL 用例通过，0 skipped。
- 一次构建因正式基线使用 `state = create(...)` 而本地使用 `state.update(create(...))`，锚点校验拒绝生成候选；随后测试明确失败于候选不存在。已按正式基线修正锚点并完整重跑，不通过整文件替换绕过校验。

## 发布与公网验收

以最新网站归属保护的正式版本为基线，先发布库存预检，再以 r2 补齐未知提交保护。只更新 `middle_live_runtime.py`、重启 `searchflow-middle-live-1`，不整树发布、不重建旧 worker。r2 正式目录为采集机 `state/aiapp124-proxy-admission-20261129-r2`，正式文件 SHA-256 为 `27ada3c387638f6d5e7c1dda1b53880165d13c96c703e1669d7a87e8d8cdc1a7`。

- r2 正式镜像候选预检与安装后，各通过 37 项独立测试：4 标签、10 正文、8 首页、3 归属、12 库存准入。模块路径和实际 SHA 均校验，外部采集与平台交互使用模拟，不冒充真实 Google 验收。
- 安装前、停止后、安装后业务快照一致；生产请求仍 74,533，图片成功历史仍 7，全部在途 0。Web 生效 11 页，中台启动配置为 11 页/每批 11。8 个其他相关服务的启动时点、状态、OOM 和重启计数不变，Web/PRD 健康通过。持续采集、出版社正文、旧 Whale 上传和领取保持 false。
- UTC 07:46:41，使用同一已续期站点 Key，真实公网提交一笔 US/en、max_items=20 的请求，job `454e593d-3a4e-4db6-9714-e7f221af52ec`。202 受理 0.2547 秒；**0.7159 秒观测到明确失败**，`proxy_pool_unavailable`、charged=0、`credit_reservation=not_requested`。没有中台 query/task；幂等重放仍为同一个 job，不新建第二笔任务。失败时延不是正常结果 8 秒或验证码 5 秒验收。
- 空间 used 前后均为 432，reserved 前后均为 0，remaining 均为 568。第一次现场脚本错误地断言完整 `/usage` 相等，因失败计数从 40 正常增加到 41 而报错；保留原始失败现场，修正为比较额度字段，并对同一笔证据重新审计，通过。没有为了让脚本变绿重新创建请求；另用生产只读数据库核验该笔任务、campaign/query/task/提交标记及全局请求数。
- 公网图片新采混合 batch 仍整批 410，额度不变；历史图片 JSONL/CSV 均 200，5 条深比较一致。这些回归没有新建搜索。
- UTC 07:47:24，供应商仍为 HTTP 503，库存 fresh=0/usable=false；固定版本正文 content 仍为 403，不能从 envelope 文本推定真正 body 已读回。
- UTC 07:47:56，该笔生产数据库只读核验通过：无 campaign、query、task 或提交标记，charged=0，全局 SERP 仍 74,533；UTC 07:48:29 最终快照确认网站、平台、分页在途全 0，11 页和全部关闭开关保持不变。证据为 `probe-database.json`、`final-snapshot.json`。

证据在 `output/aiapp124-admission-20261129/`：`r2/regression.log`、`r2/production-db-red.log`/`production-db-green.log`、`r2/preflight.log`、`r2/deployment.log`、`r2/receipts/`、`public-probe.json`、`public-probe-audit.json`、`probe-database.json`、`public-regression.json`、`final-dependencies.json`、`final-body-readback.json`。`public-probe.json` 的 `usage_unchanged=false` 是原始全对象比较结果，不覆盖改成成功；正确的额度判定另见审计文件。

## 运维、审查与回退

- 没有续期第二次、换 Key、扩权、采购或触发公司 CI，也没有提交/推送 Git。无本轮公司 CI 报告链接；本地 239 项定向通过不等于全仓通过。隔离 PostgreSQL 已停止并保留数据。
- OCR delegate 用于确定范围和加载规则，审查本轮源码、安装白名单、测试、构建、探针与文档增量；混杂工作树、历史和生成物明确排除，不宣称全仓审查。未知提交问题在审查中补回归并修复。
- 回退必须先核对无在途并停止 middle-live；先执行 r2 的 `install.py --release <r2>/release --target <正式 realtime> --rollback --apply`，恢复第一版预检；如需完全移除此轮保护，再执行第一版相同命令，恢复网站归属保护版本。两次都有独立备份与 SHA CAS；不能跳过 r2 直接用第一版覆盖。恢复后启动运行器并核验健康、11 页及关闭开关，不自动恢复采集。两版均完成只读回退预检，未实际回退生产。

## 仍未通过的全局门槛

正常 US/en 真实结果 8 秒、首页真实验证码 5 秒/中台零 Credits、实际出口与最终 URL 对齐、Top20 完整率、PAA/AIO/GEO、批量与 24 小时缓存真实计费、每日 50 美元全通道硬预算、千条真实新采及固定版本正文/标签读回，仍未全部验收。供应商恢复和 Consumer 正文权限属于当前外部依赖，不能用本地模拟或已有历史消息替代。
