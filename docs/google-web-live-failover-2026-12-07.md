# Google Web 实时健康出口恢复与 #20 验收

日期：2026-12-07，新加坡时间。范围仅为 [#20](https://github.com/YYKJ-AI/marsyooapi/issues/20) 的 Google Web 两个实时入口；不包含 Maps #18、订阅窗口全集、其他来源或整仓库上线。

## 1. 结论

已实施两轮定向部署并完成正式自测。`OpenAI / max_items=3 / deadline_seconds=90` 在两轮共四个不同实时任务上均为 `succeeded`，每次交付三条本轮关联结果。十二个不同固定版本已与本地 accepted 回执绑定，逐一回读并比较 `platform_payload` SHA-256。

这不是十二个全历史去重新 URL，也不是十一页全部扫描完成。四个样本均明确保留 `partial=true / scope_complete=false`；最终版本两个样本成功读取第 1–7 页，第 8 页在采集时间边界报告 `openserp_unavailable`，其余页未完成。请求的三条结果已满足，页面覆盖缺口没有隐藏，不宣称完整覆盖或 SLA。

## 2. 原因与实现

原正式任务只取得第一页验证码或普通 429。实时分支强制单次出口尝试，并在外层首页守卫中直接结束。即使以后取得同页成功记录，旧验证码记录仍会使守卫否决，旧 429 也可能继续触发默认冷却。

本轮修改五个生产模块：

1. `live_web_failover.py`：从已有 PostgreSQL 健康记录加载最近一小时成功、无连续失败且未冷却的出口；只在原采集截止前进行有界恢复。
2. `proxy_pool.py`：成功优选标记带有效期；保留现有轮转、共享准入、冷却和协议过滤。数据库恢复的优选有效期不重新延长一小时。
3. `discovery.py`：仅给有明确采集期限的私有 Web 实时任务启用，每页最多三个出口尝试；按宿主分组排除同 IP 的端口／协议别名。保留每次失败，不删原始请求。明确的未来 `Retry-After`、共享熔断、服务不可用和契约错误不借换 IP 绕过。剩余不足五秒不再进入旧的连接失败重试分支。
4. `serp_worker.py`：在原实时调用中装配上述策略并复用已有逐次请求审计；不增加并发、不启动新 worker、不改变任务期限。
5. `live_collection.py`：最新有效首页结果可以证明同页已恢复，但缺首页、只有后页、最新首页仍失败的情况继续拒绝。已被同页后续成功恢复的默认 429 冷却不再否决任务；明确来源等待提示仍保留。

无新供应商、注册、付款或验证码破解；没有开启无限重试、持续采集、正文下载或旧上传链路。

## 3. 契约与发布边界

本轮于 10:42 新加坡时间重新认证读取索引及实时／任务契约，HTTP 200、非登录 HTML，禁用自动跳转。snapshot：`41771cb5b375c294d180038cacfdfeb5bbfa7f46162160aafacfe6b7cfdadebc`。材料保存在 `state/web-live-recovery-20261207/docs/`。文档令牌仅用于文档，正式任务使用已有授权 Consumer 凭据，均未输出凭据。

工作树包含大量既存未提交改动。本轮从生产冻结源码制作五文件定向候选，没有把本地其他业务、历史正文迁移或未提交修改整包发布。

- 目标容器始终为 `searchflow-middle-live-1`，ID `adc9b2835f3ca2537e45a1c0c0d66257afbdf672c05759238e45b768d9bf339f`，异常重启计数 0。
- 首次发布：10:59:23；最终补充发布：11:14:26，新加坡时间。
- 最终部署遇到一条其他在途实时任务时自动暂缓，确认排空后才停止／启动目标容器；没有取消或重建那条任务。
- 最终回退目录：`/home/azureuser/searchflow-releases/web-live-failover-r2-20261207.YR3R0J/backup/`。首次原件另保存在 `web-live-failover-20261207.gFA0Cj/backup/`。
- 仅原子替换五个文件、重启此 Web 运行器；没有部署网站、中台、Maps 或原 worker，也没有执行数据库迁移。
- 最终启动和数据库生效页数均为 11，正文和持续采集仍为 false。

最终五文件 SHA-256：

| 文件 | SHA-256 |
| --- | --- |
| discovery.py | `1489a28c090619b1b732972fef93ad423f7b7cce0eea80f0f5417675e660322c` |
| serp_worker.py | `14a5b70dcf74a46d30a393a758acac942b89f10f26cc93c824164898e8242984` |
| proxy_pool.py | `fa2c4f7418f70932ff1d7fabf32a849c32dcc9390dc85a04769c6337be06c44b` |
| live_collection.py | `3a287066f7ad34ccb260412154e304834ec457b211eef4cbc9f2a6fc30d5f9af` |
| live_web_failover.py | `eae3e7fbca925dedf27dcb67cf5fba83d9cb855ed7c79f737292640c6fb0a691` |

回退前应先等待本运行器排空，再停止它、恢复对应备份文件并启动；不能在新任务运行时直接替换其状态或取消任务。最终目录的回退只回到本轮首版，若要回到本轮之前须使用首次原件并核对其他后续发布，不能恢复整个旧源码目录。

## 4. 正式同参数自测

由程序调用 Marsyoo 正式公共 API，不是只测试应用管理页面。统一入口初始响应里的 `origin=indexed` 历史结果不计入实时交付。最终结果通过对应 `live_query_id`、`collection_task_id`、指定文档／版本和本轮源请求独立核对。

| 版本／入口 | Live Query | 采集任务 | 结果 |
| --- | --- | --- | --- |
| 首版，`POST /v1/live-queries` | `lq_1c940f10fbc9552340c411990e6ca4bb` | `ctask_4ea4b40c978f657634aba5fd64ab61a1` | succeeded，新增 3／重复 0；第 1、2 页真实验证码后恢复 |
| 首版，`POST /v1/search` 实时补采 | `lq_f8b7e85a870cca3f8ec085fc3ddc9d59` | `ctask_c24d6e180ab60bf1c250bb9eed49ad98` | succeeded，新增 3／重复 0 |
| 最终版，`POST /v1/live-queries` | `lq_f4fafe6da034734f8877902bcbbfef26` | `ctask_221d54d9fe1837039cd49bdccc49a86b` | succeeded，新增 3／重复 0，72.262423 秒 |
| 最终版，`POST /v1/search` 实时补采 | `lq_a17d494e55313076098bed9b032fb4d6` | `ctask_54b6ac84d8b197246762d8ef04ff5b65` | succeeded，新增 3／重复 0，72.221957 秒 |

最后两项耗时由查询 `created_at → updated_at` 独立复算，是这两次任务的观测值，不是性能承诺。四次都未延长原 90 秒截止。

首轮验证脚本一度使用了审计表不存在的 `campaign_id` 列，读回阶段失败。修正后用原幂等键读回同一任务，没有重新采集或把脚本失败当成业务失败。最终版已接通现有审计表，逐次源请求与审计记录按查询、页码、分类和相邻完成时间匹配；时间关联不是数据库外键身份，不把它升级成未经证明的请求 ID 关联。

普通 429 的换出口恢复、明确 Retry-After 不提前请求由受控回归覆盖；正式首轮实际遇到的是验证码型 429。最终两次没有重现原始普通 429，不宣称取得其真实恢复样本。

最后只读复验：四个自有任务均终态；最终六个固定版本 6/6 载荷 hash 匹配，首版另六个也已匹配；本轮未创建订阅，自有在途 0，最终现场其他 Web 在途也为 0。原数据保留，未修改工单状态或发送 GitHub 评论。

## 5. 测试、审查与已知限制

1. 新回归在修复前实跑，初版 6 项失败，覆盖首页不能恢复、旧失败否决成功等真实边界；修复后通过。
2. 审查发现临近截止的连接超时仍可落入旧重试分支。同镜像首版复现 `3 次请求而非 1 次`，最终版阻断该分支；没有放宽截止时间。
3. 最终工作树非数据库相关组合：116 passed、37 subtests；另一次包含数据库文件但未配置数据库的执行有 13 skipped，不把这些跳过计为通过。
4. 最终生产冻结候选的独立 UTF8 PostgreSQL 定向回归：79 passed、5 subtests、0 skipped、0 failed。
5. 最终实际生产挂载源码、相同镜像、断网只读回归：75 passed、5 subtests、0 skipped、0 failed；覆盖健康优选、物理宿主别名、失败后成功、三次上限、时间边界、共享限制和旧首页负向保护。
6. 扩展冻结回归有一项既存失败：`test_result_records_with_one_statement_and_serializes_concurrent_cooldowns` 期待单 SQL，原生产冻结实现执行多条。发布前冻结包同命令也复现该失败（40 passed／1 failed）；扩大组合为119 passed／1 failed。没有修改无关存储实现或把该检查报为通过。另四个较新发现模块测试与旧冻结版本不兼容，在发布前后均同样失败，证据单列保留。
7. 验证期间实际生产另有截止时间契约更新，非本轮五文件发布。四个旧测试 fixture 缺少合法 `deadline_at`，因此先在新前置校验失败。只补齐有效测试输入，保留首页失败、不得入库和等待不重采的原断言；没有降低生产校验。补齐后针对实际挂载的 75 项通过。
8. 按 OCR delegate preview／rule 对本轮九个业务与测试文件及生产差异完成审查；一项时间边界问题已修复，最终无本轮确认的阻断发现。未审查整个脏工作树，也未宣称全仓库测试全部通过。

证据目录：`output/web-live-recovery-20261207/`。关键文件为 `production.patch`、`deployment-r2-wait.jsonl`、`postdeploy-r2-final-tests.log`、`frozen-targeted-final.log`、`formal-r1-continued.jsonl`、`formal-r2.jsonl`、`final-readonly.jsonl`、`final-r2-readonly.jsonl`、`runtime-final.json`。`run_regression.sh` 会在退出时停止本轮临时 PostgreSQL。

本轮完成的是 #20 两个实时入口的健康出口优选、有界恢复、上线和原参数成功交付验收。来源仍可能持续拒绝访问；十一页完整覆盖、全部代理长期健康、并发压测、SLA、Maps #18 及其他接入问题不属于本次通过结论。

## 6. 后续十一页补验

同日后续使用最新契约推荐的显式 300 秒截止，两个正式实时入口均取得 11/11 页、`partial=false`，六个固定版本通过载荷哈希读回。原 90 秒失败边界和本报告历史结论保留，不改报为 90 秒内完整。Maps 全覆盖仍缺来源。详见 `google-maps-web-coverage-2026-12-07.md`。
