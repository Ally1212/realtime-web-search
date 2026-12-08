# GS-04 尽力采集、部分交付与跨轮续采

最新状态：2026-12-07 20:56新加坡时间已获授权发布至Web独立运行器；新订阅两轮均终态succeeded，但第二轮固定版本读回是12月4日旧载荷，**两轮完整验收未通过**。订阅已暂停、无本次在途。21:31后的只读排查证实新消息accepted且事件键不同，但复用旧内容版本，详见[固定版本错配排查](google-web-gs04-pinned-version-mismatch-2026-12-07.md)。下方“本地开发候选／未发布”为发布前历史记录，不能当作发布后的状态。

## 范围与验收标准

用户已同意继续优化GS-04的显式`web_mode=link_discovery`：前11页是尽力采集范围，非每轮成功的硬门槛。只调整该模式，不改变GS-02、发布时间窗口模式或其他来源。现有工作树的News改动保留，不作为本次变更。

1. 可恢复的来源中断且已有已确认有效链接时，允许部分交付成功；保留缺页、限流和未完整覆盖标记。
2. 无已确认交付且来源受阻时仍失败，不伪装成正常空结果。权限、无效目标、字段校验及入库失败不降级为成功。
3. 完整保存待交付链接及未完成快照。先交付积压，积压耗尽后续采缺页，不重复采成功页，不重复交付。
4. 交付游标可前进，但不完整快照的覆盖水位不前进；未知发布时间与原first_observed_at不变。
5. 保留原有有界采集/冷却逻辑；新轮次不早于已持久化retry_at发请求，不延长实时查询期限。

## 风险、不变量与覆盖矩阵

| 风险/需求 | 场景 | 独立判定 |
| --- | --- | --- |
| 缺页被当整轮失败 | 保存8页，第9页429超出本轮恢复预算，返回有效链接 | 回执确认后complete；partial=true、scope_complete=false、水位保持since |
| 待交付结果丢失 | 首轮上限1但快照有3条，重开journal继续第二轮 | pending_items持久；不同链接；零新增来源请求 |
| 缺页永远不再扫 | 清空积压后仍有缺页 | 非空cursor；恢复既有页及时间、retry_at；只请求缺页 |
| 已交付重复发送 | 续采返回成功页中的旧链接 | 同订阅持久ledger排除，回执不重复计数 |
| 重启或跨租户串快照 | 重开journal、其他scope或无效cursor | 原scope继续；外来cursor明确失败 |
| 错误降级 | 无有效链接、目标未解析、拒绝访问、非发现模式、入库未确认 | 不产生部分成功checkpoint |
| 误报完整覆盖 | 从部分快照续交付积压 | snapshot_complete仍false，warnings及未前进水位持续保留 |
| 最终补齐 | 后续轮次恢复缺页 | 保留原观察时间；完整后允许更新覆盖水位并清空scan续采状态 |

Given/When/Then：用真实Runner、SQLite journal、既有HTTP替身验证回执及两轮状态，用真实SourceScanner与受控GoogleBlocked/时钟验证冷却与成功页跳过。不用真实Google稳定性作为可重复回归条件。

## 实施与复核

- 先运行新增回归观察旧代码失败，再增加独立发现模式helper及最小Runner接入，复跑新增、原关键词/续采/导出和数据库journal测试。
- 保留生产失败任务及旧证据，不修改其终态，不自动恢复已暂停订阅。
- 最新文档2026-12-07认证读取：snapshot `41771cb5b375c294d180038cacfdfeb5bbfa7f46162160aafacfe6b7cfdadebc`；核对collection-modes.md和/openapi.yaml。普通任务允许自定义result，complete仍必须在accepted/duplicate及文档版本引用确认后执行。
- 本地实现及验证不等于生产部署或生产两轮验收。发布前需要单独授权，且须在生产冻结代码上制作仅含本功能的补丁，不能覆盖工作树原有News差异。
- 测试由助手设计及执行，独立人工审阅尚未完成，不冒充独立QA签字。

## 持久化与返回字段

- 新增小表`sf_web_discovery_scans`，每个订阅scope保留一份最近扫描进度，并绑定输入cursor。SQLite及PostgreSQL运行器均支持；只在已有发现模式开关开启时创建，不执行旧正文或全量迁移。
- 扫描进度独立于交付成功与否：即使缺页且无新链接、不能成功完成本轮，也保留最新`retry_at`，避免下一轮拿旧游标提前重试。scope/cursor不匹配时不复用。
- 成功完成的扫描不被当作失败恢复缓存复用，后续无积压轮次正常开启新搜索，避免永久冻结在旧快照。
- 目标、必需字段或权限校验失败的快照不作为可恢复快照复用；记录不可复用标记覆盖旧缓存，原始失败详情仍在任务journal中保留。
- 不完整快照保留原覆盖水位；调度器加入的60秒重叠窗口不使水位逐轮倒退。积压游标可以变化，但完整覆盖水位不前进。
- 部分交付返回`partial=true`、`delivery_status=partial`、`completion_scope=visible_results`、`scope_complete=false`、`checkpoint_advanced=false`、`coverage_warnings[]`。`web_window_coverage.snapshot_complete`保持false。
- `link_discovery.scan_resume_pending=true`表示仍有缺页断点；`watermark_basis=unchanged_coverage_watermark`表示冻结覆盖水位；实际继续扫描时用`resumed_from_task_id`记录接续来源，不冒充纯粹的`reused_snapshot`。
- 尚无确认回执时保持`delivery_status=none`，即使内部已准备部分checkpoint也不对外报告“已交付”。只有全部所选项确认后才可调用complete。

以上为本地开发候选字段和行为，尚未发布；不改写此前生产失败任务或其回执。

## 本地复测方法

在仓库根目录执行：

```sh
bash output/gs04-best-effort-20261207/run_tests.sh
```

脚本使用本机PostgreSQL 17创建独立临时库，设置TEST_DATABASE_URL运行相关回归，退出时停止临时数据库。不连接生产，不创建真实订阅，不触发Google请求。日志和JUnit位于同目录。测试包含真实Runner、SQLite重开及PostgreSQL DirectJournal的持久化验证；来源和中台HTTP为受控替身，不是生产两轮验收。

已知基线失败：`tests/test_keyword_trends.py::KeywordContractTests::test_keyword_default_survives_all_backend_boundaries`的既有live_query样本未提供deadline_at，触发deadline_missing。已加载本次修改前的Runner重跑同一测试，仍失败，相关契约文件和该测试未修改；证据`output/gs04-best-effort-20261207/preexisting-trends-failure.log`。本轮不修改无关Trends测试，也不删除或跳过该检查以凑全绿。

## 最终验证记录

以下为发布前本地验证记录；生产发布及实测另列。

1. **新增功能回归通过：11项、5个子测试。** 包括SQLite重开、真实PostgreSQL DirectJournal、两轮积压交付、第三轮只补9–11页、重复链接排除、冷却持久化、覆盖水位不倒退、空交付/权限及目标校验失败不降级。
2. **扩大回归非全绿：276 passed、119 subtests passed、1 failed、0 skipped，48.97秒。** 唯一失败为上述修改前已存在的Trends样本。总回归包含11项新增测试，不重复相加统计。完整日志`output/gs04-best-effort-20261207/regression.log`及`junit.xml`。
3. **静态与差异检查通过。** 四份新增/修改Python文件均可解析，新增代码无行尾空白，git diff --check通过；原有middle_keyword_sources.py与本轮备份逐字一致，既有News改动未回退。
4. **范围内代码自审完成，非独立人工审查。** 使用OCR delegate的文件清单与规则，由当前助手审查本次5份源码/测试/说明文件。修复了失败后新冷却丢失、恢复后冻结旧快照、水位倒退、未确认交付误报及无效快照复用问题；范围内无尚未处理的已确认发现。不是全仓库审计。
5. **未发布、未做生产新两轮验收。** 本轮没有创建生产订阅、改变开关、迁移生产库、重启服务或部署代码。先前生产失败任务及暂停订阅保持原样；后续发布必须先取得明确授权，完成冻结代码上的窄补丁、备份和生产小样本复测。

## 获授权的生产发布

1. 2026-12-07 20:46重新认证读取索引、collection-modes.md及/openapi.yaml，三者HTTP 200，snapshot仍为`41771cb5b375c294d180038cacfdfeb5bbfa7f46162160aafacfe6b7cfdadebc`；禁止跳转，凭据未输出。读取证据位于`output/gs04-best-effort-20261207/production/`。
2. 从实际生产挂载提取冻结源码，只改`middle_keyword_runtime.py`、`middle_direct.py`，新增`web_discovery_completion.py`；逐文件差异确认其余realtime模块不变。没有把工作树的News改动或其他未发布功能整包带入。
3. 冻结候选定向回归：178 passed、60 subtests passed、0 failed、0 skipped，26.92秒；另3项与旧冻结接口不兼容的较新News、正文读回、Maps测试不在该定向命令中。两项PostgreSQL持久化测试实际执行，临时库退出后停止。
4. 扩大冻结检查：202 passed、62 subtests passed、6 failed，25.63秒；6项在未修改的生产冻结原件上全部复现。原因分别为较新News retry_after参数、批量正文读取方法、Maps place_delivery方法、两项较新预采集方法及旧fixture缺deadline_at。本次没有修改这些无关模块，也不把扩大检查报全绿。原日志保留。
5. 同生产镜像、断网且不挂载凭据的非数据库检查：124项通过、0失败、0跳过，25.579秒。数据库项由上述独立临时PostgreSQL组合验证，不冒充已在断网容器连接数据库。
6. 发布前无在途Web任务，原子替换三文件后仅停启`searchflow-middle-live-1`，未重建容器；20:56:42启动成功、注册成功、异常重启0。原任务journal哈希不变，其他136个运行容器身份与启动时间不变，restart策略保留unless-stopped。只由现有发现模式初始化创建`sf_web_discovery_scans`小表，没有执行全库或历史正文迁移。
7. 页数启动配置与数据库生效配置均为11，continuous_enabled=false、body_enabled=false。独立News、Trends、Maps、原worker、数据库、网站与网关均未发布或重启。
8. 发布后实际挂载源码、同镜像断网检查再次124项通过、0失败、0跳过，25.466秒。另按当前四功能小样本标准执行本地隔离组合，131 passed、34 subtests passed、0 failed、0 skipped，11.44秒；覆盖历史权限/筛选/分页、实时恢复/期限、精确版本/导出及GS-04断点/去重/冷却，不代表整个仓库全绿。

回退原件：`/home/azureuser/searchflow-releases/gs04-best-effort-20261207.dpOJL2/backup/`。先暂停本次测试订阅并排空在途，再停Web独立运行器、恢复两个原文件并撤回本轮新增helper、启动。保留新表、原任务和交付ledger，不删除历史数据；不能恢复整个旧冻结目录覆盖其他发布。

| 生产文件 | SHA-256 |
| --- | --- |
| middle_keyword_runtime.py | `7fb47b6a8166767bfbde70052c8937ccc8c002df770c56474b19c6a0f0c4c261` |
| middle_direct.py | `918c68d9383f191cbd6a9a4309cb4d2f91c4d99a07dc226bfdb4e699fe327de7` |
| web_discovery_completion.py | `222ac9b042828550208cb7f57ac3656af536bacfcd421ecf2b2b3e5c91ea9bf0` |

## 生产两轮验收方法

仅创建一个具名订阅，OpenAI、US/en、link_discovery、180秒间隔、每轮最多1条、max_attempts=1；创建请求固定幂等键。观察上限40分钟，看到第二轮任务即暂停计划防止第三轮；暂停不取消在途。失败或超时也须执行暂停并报告剩余在途，不另建任务隐藏失败。

判定分开检查：调度和领取；每轮真实accepted/duplicate回执；任务返回与journal中固定版本集合一致；根据本地保存的来源页或上一轮pending独立重建期望载荷并读回比对hash；两条规范URL不同；未知发布时间仍null；实际CSV/JSONL逐字段一致。第二轮复用积压时确认零新来源请求及原观察时间，不冒充新搜索。

缺页时额外核对partial=true、scope_complete=false、checkpoint_advanced=false、coverage_warnings、缺页断点及原覆盖水位不变。来源健康时可完整结束；不为了制造限流分支而额外向Google施压。本轮未实际触发的生产分支须与受控回归结果分开记录。

测试程序`output/gs04-best-effort-20261207/production/acceptance.py`需要在已有生产容器内读取授权Consumer凭据；不应在本机直接执行或复制凭据。另行重跑会产生真实来源请求，须重新明确授权，使用新测试名及幂等键、备份证据，并保留finally暂停逻辑。`observe.py --final`只读复验本次订阅、精确版本及安全开关，不创建任务。

当前四功能本地复测命令：在仓库根目录执行`bash output/gs04-best-effort-20261207/production/verify_four_local.sh`。需要现有`.venv`和本机PostgreSQL 17；该脚本创建并停止独立临时数据库，不调用真实Google或创建生产订阅。日志`four-features-local-tests.log`及`four-features-local-junit.xml`位于同目录。
