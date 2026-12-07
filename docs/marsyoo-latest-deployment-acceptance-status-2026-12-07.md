# 最新部署与自测验收状态复核

核对时间：2026-12-07 13:26–13:30，新加坡时间。接续昨晚测试调查，重点核对 Web 恢复、Maps 最新可见结果完成策略及采集契约修复；不是全仓库代码审查或所有来源完整验收。

## 结论

本轮已部署修复的限定自测验收通过。不能据此宣称所有来源、所有模式、完整历史窗口或来源全集全部验收通过。

此前报告中的 Maps 状态需要按 12:44:07 的新部署更新：生产已启用 `keyword_completion_policy=visible_results`。真实来源完成、选中结果确认入库后，可以成功完成当前可见结果交付；覆盖不足继续明确标注 partial，不把地点或评论全集缺口变成已解决。真实来源超时和入库失败仍报错。

## 本轮新执行的核验

1. 最新契约：认证读取索引及四份相关 Markdown，全部 HTTP 200、非登录 HTML、禁用自动跳转。snapshot 为 `41771cb5b375c294d180038cacfdfeb5bbfa7f46162160aafacfe6b7cfdadebc`。读取时间与逐文件哈希在 `state/latest-deployment-status-20261207/manifest.json`。文档令牌未用于业务接口。
2. 当前生产：通过 SSH 只读检查六个服务，均 running、RestartCount=0。抽查的契约文件与最新生产验收基线一致；Maps 三个最新部署模块、Web 五个恢复模块的 SHA-256 全部匹配。未将抽查描述为全部源码逐字核对。生产 Maps 策略确认为 visible_results。证据 `state/latest-deployment-status-20261207/runtime.jsonl`。
3. Web 两个既有正式任务：重新读取生产数据库，均 succeeded、非 partial，成功页均完整为 1–11，三个回执各自保留；启动和生效页数均为 11。持续采集、正文仍关闭。证据 `state/latest-deployment-status-20261207/web-current-audit.json`。此前六个固定版本载荷哈希验证记录保留，本次数据库复验没有重新做六次远端载荷哈希读取。
4. Maps 四组正式订阅、五个既有正式任务：重新通过 Consumer 读取确认，全部暂停且任务 succeeded、无 last_error；重新查询两项非空任务的六个 accepted/duplicate 回执，与已完成任务的 document/version 等身份逐项一致。策略与三个部署哈希匹配。证据 `state/latest-deployment-status-20261207/maps-current-audit.json`。本次未重新创建订阅、没有新采集；既有六个固定版本可读证据见 `docs/maps-visible-completion-2026-12-07.md`，不宣称 Maps 完整载荷哈希往返已验。
5. 当前工作树回归：执行 `bash output/maps-partial-completion-20261207/run_regression.sh`，独立临时 PostgreSQL，186 passed、118 subtests passed、0 failed、0 skipped，43.95 秒；退出时临时数据库已停止。日志 `state/latest-deployment-status-20261207/current-regression.log`。
6. 当前期限、Web 恢复、入库保护定向回归：执行 `.venv/bin/python -B -m pytest -q tests/test_live_contract_deadlines.py tests/test_live_web_failover.py tests/test_middle_ingest_guard.py`，47 passed、0 failed、0 skipped，0.62 秒。日志 `state/latest-deployment-status-20261207/current-contract-web-tests.log`。

## 按验收对象区分

| 对象 | 目前状态 | 不可扩大成的结论 |
| --- | --- | --- |
| Web 两个实时入口恢复 | 已部署；既有正式 90 秒任务各交付三条，300 秒两个任务各完成 11 页；本轮重新核对生产页覆盖和部署哈希 | 不证明 90 秒完整 11 页、所有查询稳定、并发或 SLA |
| Maps 可见结果完成策略 | 12:44 最新部署生效；四组正式订阅、五个任务成功；本轮 Consumer 只读复验通过 | 不证明 Seattle 地点全集或单店第六条评论已补齐 |
| 截止时间、事件身份、预检与背压 | 已有六服务定向发布及真实四来源交付证据；本轮抽查部署和重新跑定向回归通过 | 不代表全部来源模式和负向组合签字齐套 |
| 验证 Key 过期及协议补验 | 最新记录已完成同 Agent 同 scope 轮换、真实任务、暂停/重启/恢复及四来源合成异步协议；临时验证实例和 Key 已主动回收 | 不把测试结束后的401当成生产故障；不把合成异步协议当成真实来源异步指标采集能力 |
| 独立 QA / 工单 | 本轮新读 GitHub，#3/#4/#5/#6 CLOSED，#18/#20 仍 OPEN | 自测通过不代表维护者独立 QA 已按最新口径复验或关单 |

Web 严格发布时间、News 热门七日 RSS 截断、Trends 历史窗口和稳定事件 ID、Maps 地点与评论全集仍有来源限制。普通任务取消、独立 QA 指定资源延迟领取、所有来源连续周期两轮及真实来源异步指标等完整验收项仍未齐套，详见最新 `docs/marsyoo-collector-contract-repair-2026-12-07.md`。这些边界不应被覆盖为“全部修好”。

## 源码核对范围与失败记录

- OCR delegate preview/rule 已执行，规则存于同证据目录。预览选中六个条目：三个 Maps 相关源码文件的本轮完成策略、持久化与水位差异已核对；`stage`、`task-`、`task_type,state-` 三个既存无关条目跳过。范围内条目核对3、跳过3；全仓其余24229条目按本轮范围排除。没有将本次定向核对称为全仓零缺陷审查。
- 首次现场脚本将 flush 误传给 json.dumps，执行失败；第二次脚本假设每个冻结实例都有 middle_keyword.py，再次失败。均为本轮只读核验脚本错误，不是业务故障；随后按实际存在模块采集，完整六服务快照及两份实际任务审计已成功。没有重启、部署或修改生产配置。
- 本轮只新增复核材料和本地忽略目录中的核验工具/日志；未改业务代码、工单状态或权限，未用已回收临时 Key 绕过验证生命周期。
