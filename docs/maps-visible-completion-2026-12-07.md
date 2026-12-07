# Maps 可见结果交付：完成策略与发布记录

## 口径

本次按用户批准的“当前能够可靠采集的结果可正常交付，不因无法证明全量而一律报错”实现。它修复的是 Maps 关键词订阅的完成判定，不是补出 Google 没有返回的第六条评论，也不是证明 Seattle 所有地点已经采齐。

只有真实来源调用完成、选中结果全部取得 accepted/duplicate 且绑定固定 document/version 时，覆盖不足才允许完成。短周期窗口有一项明确例外：来源提供了有稳定身份和有效日期的评论，且这些可见评论全部早于或等于 since，可以正常完成“本窗口可见新增 0 条”，仍标记 partial、不推进水位。没有任何有效来源观测、仅有未来日期、来源超时、上游失败、入库未确认仍按真实错误处理。地点/评论完整性缺口继续保留在 `maps_review_coverage`，结果明确 `partial=true`、`delivery_status=partial`、`scope_complete=false`。

## 最新契约

2026-12-07 12:11 新加坡时间，认证读取 Marsyoo 索引、任务模式、Collector 参考、验收规范及 OpenAPI，均 HTTP 200，非登录 HTML。snapshot：`41771cb5b375c294d180038cacfdfeb5bbfa7f46162160aafacfe6b7cfdadebc`。读取清单：`state/maps-partial-completion-20261207/docs/manifest.json`。

重要约束：成功的周期任务若省略 checkpoint，中台会默认从上一成功任务的 until 推进。因此本次部分交付必须显式报回 `high_watermark=本轮 since`、空 cursor，不提交 until，保留未完成窗口。平台本身仍有七日补采范围限制，不是无限期无损回补保证。

## 实现

- `middle_maps_keyword.py` 增加覆盖警告白名单及策略读取；任何关键词真实失败或超时均不能被另一个关键词的覆盖提示掩盖。
- `middle_keyword_runtime.py` 仅在首次领取新的 Maps 任务时快照策略；旧任务不被配置切换追溯改写。
- `middle_keyword_sources.py` 保存有效可见评论相对本轮窗口的计数，不把已有的旧评论伪装为本轮新增。
- 覆盖不足且全部选中结果已确认入库，或满足上述有证据的空新增窗口，才生成部分完成 completion，并附中文提示“本次可见结果采集已完成；地点或评论覆盖有限，未推进完整采集水位”。
- 新增结果字段：`completion_scope=visible_results`、`scope_complete=false`、`window_complete=false`、`checkpoint_advanced=false`、`coverage_warnings`。
- 默认仍是 `strict`；生产仅 Maps 配置显式启用 `keyword_completion_policy=visible_results`。News、Trends 和 Web 不套用该策略。

## 发布与回退

首轮于 2026-12-07 12:27:57 新加坡时间部署；真实短周期测试发现空新增窗口仍被覆盖校验报错，补回归复现并修复后，于 12:44:07 再次部署。两次都仅停止/启动 `google-workbench-backend-maps-1`，容器 ID 保持 `33c9c3be4f2241001e847bb881190e23aec8a532cf1fe84283a9e9effcb454a0`，RestartCount 0，注册正常，重启策略 `unless-stopped`。

从实际生产挂载源码建立隔离候选，最终仅更新上述三个模块及一个配置字段，没有把本地工作树整包覆盖到服务器。生产文件 SHA-256：

- `middle_maps_keyword.py`：`83b6bccae9515d2746fd167d933c9541a4c0ea72371c5e47833e5b8f844a17de`
- `middle_keyword_runtime.py`：`9df7a8b89890b8eee33e1cf2262a5f6422ab8f01a8bf57a71c290fd40cd8c91a`
- `middle_keyword_sources.py`：`15d9dba73dc2132903613982499ec39f9a9ded7aa7d490dc81019fa8f2a300c0`

发布有代码与配置 CAS、空闲门禁、备份及回退。每次部署前后原 Maps journal 签名相同、在途为 0。最终补丁回退上一版的备份目录为采集机 `searchflow-releases/maps-visible-empty-20261207.vb0a97/backup`；首轮前的严格策略原备份仍在 `searchflow-releases/maps-visible-completion-20261207.tqU30q/backup`。包含私密配置，不提交 Git、不输出内容。回退必须先确认无在途任务，再停止目标服务、恢复相应模块及配置、启动并验证注册与实际挂载；不能在运行任务中途切换完成口径。

## 自动回归

1. 最终工作树隔离 PostgreSQL 回归：186 passed、118 subtests、0 failed、0 skipped。日志 `output/maps-partial-completion-20261207/empty-window-regression.log`。
2. 新增可见交付回归共 12 项、2 subtests。覆盖默认严格行为、无来源观测、只有未来日期、有有效旧评论但无新增的窗口、真实来源失败、未确认入库、duplicate 回执、旧任务策略固定、complete 超时重放以及全覆盖水位。
3. 生产原版在同镜像断网容器复现两项预期完成判定失败；首轮候选及部署后各 55 项通过。空窗口补丁又独立复现 1 项失败，修复后最终候选及部署后实际挂载各 57 项通过，没有跳过。
4. OCR delegate 定向审查三个生产补丁、新测试、发布/验收/最终审计工具及相关脚本和本文；无未解决的高、中、低严重度发现。范围与早期工具失败记录见 `output/maps-partial-completion-20261207/review.md`。

工作树存在其他历史改动。初次生产镜像测试误包含两个尚未部署到 Maps 的 News 新行为用例，以及遗漏测试 fixture；修正测试打包与生产范围后重新通过，未为通过这些无关检查扩大生产部署。生产私密配置权限为 600，发布工具改由既有 sudo 执行，未放宽权限。

两次正式诊断失败均保留：一分钟单店订阅 `ctask_641a2e1eb29728bf65cebdc814d6c1fc` 只有窗口外旧评论，首轮代码报 `google_maps_reviews_unconfirmed`；该边界是第二轮补丁的修复对象。扩大到 60 家预算（深度 10）的 Seattle 探针 `ctask_163e2de4c28ca45de42175925d8316d3` 真实来源超时，已确认交付 2 条但仍报 `maps_timeout`，没有把超时改成成功；后续先按深度 4、显式最多 21 家复测，再按不传 max_places 的原默认请求复测，二者均通过。新的完成策略不保证任意范围都不超时。两组诊断订阅均已暂停，不改写旧失败历史。

## Web 保持情况

Google Web 健康出口选择与有界恢复已在前轮部署；本轮没有重启或覆盖 Web。此前两个正式入口均在客户显式 300 秒截止内完成 11/11 页、`partial=false`，六个固定版本载荷 hash 匹配；证据见 `docs/google-maps-web-coverage-2026-12-07.md`。

最终 Maps 补丁发布后于 12:49:19 再次只读复验：两个 Web 任务仍 succeeded，数据库成功页均为 1–11，启动及数据库生效页数均为 11，五个恢复模块 hash 未变，持续采集和正文仍关闭。没有把 90 秒截止延长，也不作 90 秒内完整十一页或长期 SLA 承诺。

## 正式订阅验收

正式验收通过 Marsyoo 公共 API 创建受控订阅，使用生产采集器及真实入库回执，独立 Consumer 固定版本读回；不是只浏览 `/portal/applications` 管理页面。验收脚本 `output/maps-partial-completion-20261207/formal_test.py` 同时检查部分标记、平台 checkpoint、原始覆盖缺口、下轮窗口及测试订阅最终暂停。

已完成的正式结果：

| 场景 | 正式任务 | 结果 |
| --- | --- | --- |
| 单店一分钟窗口，两轮 | `ctask_7ead70e6977564bb0cb54a43132a699b`、`ctask_85ffd5b41566269a78e3500c5747924f` | 均 succeeded、partial。每轮来源可见 5 条有效旧评论，全部在 since 之前，因此本轮交付 0，不伪造新增。 |
| 单店七日窗口 | `ctask_57af45a1c65d67156376f7d00681af28` | succeeded、partial；来源仍 5/6，accepted 5、duplicate 0，五个固定版本独立 Consumer 可读。不是声称补齐第六条。 |
| Seattle 显式最多 21 家、深度 4 | `ctask_c9fb6e7cf922c45896e69aeaedadaafe` | succeeded、partial，未超时。来源原始 36 家，按本次上限返回 21 家；105 条可见评论都早于窗口，交付 0。不把原始地点数或旧评论数算作本轮新增。 |
| Seattle 不传 max_places，原默认范围 | `ctask_dcd66abd2b2868081e091ff9ac67f576` | succeeded、partial，未超时；请求预算默认 100 家、深度 4，实际 36 家、180 条可见评论，1 条位于本轮七日窗口，accepted 1、duplicate 0，固定版本可读。 |

上述四组订阅均暂停，五个任务均成功终态且 last_error 为空。单店订阅为 `cspec_d429307d8494217929d4db6ab72498d6`、`cspec_aba8385619614e78c8f9cbd0e97b82c7`；21 家 Seattle 为 `cspec_3fd137b808cbd65802bbc2257a97017c`；默认范围 Seattle 为 `cspec_a3716bf4e51e5de12a7f50fcf6164351`。平台订阅摘要 latest_task 也均 succeeded，而非只把本地记录改为成功。

真实下轮窗口核验：首轮 since 为 `2026-12-07T04:44:15.54239194Z`、until 为 `2026-12-07T04:45:28.682606986Z`；第二轮 since 为 `2026-12-07T04:43:15.54239194Z`，恰好在原冻结水位前重叠 60 秒，没有跳到上一轮 until。中台成功提交的 checkpoint 与本地一致，包含平台只读 committed_at。

Maps 固定版本已验证可读、来源与时间窗口一致；完整 platform_payload 未用于哈希深比较，不宣称载荷逐字往返验证通过。

四组正式验收进程退出码均为 0。独立最终审计按精确 subscription ID 查询（平台订阅列表不返回 name，不能靠名字查找），检查所有测试计划暂停、五个任务终态、此前两组诊断失败也无遗留在途、部署 hash/策略及持续采集关闭状态。单店与 Seattle 共六个固定版本可读，终态回执另行查询核对；这不改变 Maps 缺少完整载荷哈希证明的限制。

结论：用户批准的“可靠交付当前可见结果，覆盖不足只提示，不误报成采集失败”已完成开发、两轮发布及正式验收。来源全量覆盖仍未获得证明；真实 maps_timeout、上游失败和入库失败仍报错。GitHub #18/#20 未发评论、未关单，不把新的产品完成口径冒充原工单全量覆盖要求已达成。
