# AIAPP-124：标准正文最小发布（2026-11-29）

## 结论

**真实标题、域名、摘要组成标准正文的补丁已部署，两条采集入口已启用；整体任务仍未达标。** 本轮没有新搜索或对外上传，没有把历史回放、模拟上游或固定版本 payload 校验当作标准正文真实读回成功。

这里的标准正文是工程规格规定的 `title + domain + snippet`，不是出版社全文。前一阶段的首页保护仍在，普通深采保持 11 页，自动持续采集及出版社正文开关保持关闭。

## 1. 修复内容

从正式冻结目录取得当前三个模块作为基线，发现 `link_message()` 不生成 `content.body_text`，网站与平台入口也没有显式启用标准正文。没有直接发布包含其他候选的大量本地修改。

1. `middle_ingest.py`：仅显式 Google Web snapshot 模式生成标准正文；标题、规范化链接的 hostname、摘要必须都是真实非空字符串。缺失时不补造正文、不声明该条具备 body 能力。正文使用 `body_format=plain` 并标记 `text_role=serp_title_domain_snippet`，新表示的事件身份与旧无正文表示分开，重复执行身份稳定。
2. `middle_live_runtime.py`：网站采集入口和注册/领取显式启用标准正文。固定版本 envelope 携带同一 `search_snapshot_text` 并纳入 payload hash；输入消息不被原地修改。既有 `readback_verified` 仍只表示既有 payload 读回语义，新增 `standard_body_readback_verified=false`，不声称已读取中台独立正文。
3. `middle_direct.py`：平台领取与采集入口同步启用 Google Web body。News、Trends、旧默认调用的正文语义不变，图片新采退役保护不变。

本地另修正默认 `collector_capabilities('google_web')` 不再无条件声明 body；只有显式 Web snapshot 注册才具备该能力，News 即使误传 snapshot 参数也不得声明 body。正式基线原本没有这个默认声明，本次候选保留其正确默认行为。

## 2. 发布与回退

- 发布目录：`/home/azureuser/projects/realtime-web-search-openserp/state/aiapp124-standard-body-20261129`。
- 正式目标：`/home/azureuser/searchflow-releases/web-live-deadline-delivery-20261119/realtime`。
- 安装器增加固定 `standard_body` 白名单，只有上述三个文件；逐文件 SHA-256 CAS、编译预检、备份、回退预检及安装回执均执行。文件清单见 `output/aiapp124-standard-body-20261129/release/manifest.json`。
- 先复制完整正式依赖到隔离 preflight，再覆盖三文件，以正式镜像执行测试。使用显式 `PYTHONPATH`、实际模块根目录及摘要检查，防止导入镜像内同名第三方包。
- 仅停止并恢复 `searchflow-middle-live-1`，Web/PRD、News/Trends、普通 worker 与 OpenSERP 六个相关服务启动时点及重启计数不变。没有覆盖 Web 静态页或部署整个脏工作树。
- 预检首次复制候选时，非 root shell 无法展开受限 state 目录中的 glob，导致 cp 失败；改在 sudo shell 中展开后重新预检通过。该失败发生于正式安装前，没有改动线上代码。macOS tar 扩展属性警告不是测试失败。

回退需先核对无在途并停止 middle-live，然后执行：

```sh
python3 <release>/install.py --release <release>/release --target <正式冻结目录>/realtime --rollback --apply
```

恢复运行器后重新核对健康、开关、11 页和业务快照。若文件摘要被其他发布改变，安装器拒绝覆盖，不用整包回滚恢复旧图片采集功能。

## 3. 验证结果与边界

1. **红绿验证有效。** 从生产基线执行同一正文测试得到 19 failed、2 passed（包含参数子用例）；冻结候选与安装器为 18 passed、21 subtests passed；本地正文、上传消息及图片运行时回归为 26 passed、20 subtests passed。
2. **本地最终定向回归通过。** 149 passed、50 subtests passed，0 failed、0 skipped，11.01 秒。覆盖标准正文、中台消息/运行器、平台任务、首页保护、查询、图片退役及安装回退。数据库显式使用本任务隔离 PostgreSQL `127.0.0.1:55474`，未在生产数据库运行测试。编译、发布 shell 语法及涉及已跟踪文件的 diff 空白检查通过。
3. **正式镜像及安装后测试通过。** preflight 与正式 `/app/realtime` 各执行 10 个正文测试；每个被加载模块路径和 SHA 均匹配发布 manifest。上线后再执行 8 个首页安全测试，全部通过。上述外部采集、平台和结算调用有模拟，不是实际时延或 Credits 验收。
4. **真实历史消息构建校验通过。** UTC 06:52:47 只读选取最近 20 个成功 Web 首页请求，126 条有效链接均具备真实标题、hostname、摘要；126 条生成正文逐项精确比较，并核对绑定 envelope 与 hash。没有对外发送消息。这个样本是筛选后的历史成功首页，不是随机新采 Top20，不用于宣称 ≥98% 或千条质量门槛通过。
5. **生产业务状态不变。** UTC 06:52:15 正式快照 SERP 请求 74,533、图片成功历史 7、网站/平台/分页在途均 0。持续采集、出版社正文、旧 Whale 上传/领取均 false；生效 Web 11 页，中台启动 11 页且每批 11。Web 容器原本每批 3 的启动配置保持不变，不混称所有容器每批均 11。安装前后业务快照一致，Web/PRD `/healthz` 正常。

证据目录为 `output/aiapp124-standard-body-20261129/`，日志位于 `evidence/`，正式回执与快照位于 `receipts/`。没有触发公司 CI，因此没有公司报告链接；没有提交或推送 Git。OCR delegate 只对本轮生产增量、安装器白名单、测试及发布脚本做范围审查，其余混杂修改明确跳过，不宣称全仓审查或全仓测试通过。

UTC 06:55:51 最终复验：10 项正文运行时测试再次通过，正式路径与摘要匹配；请求、在途、11 页与关闭开关不变，middle-live 和独立 Tranco 容器均 running、OOM=false、RestartCount=0，Web/PRD 健康正常。本任务隔离 PostgreSQL 随后已停止，数据保留。审查清单对最终 preview 的 1,077 个可审项逐项归类，其中 9 项本轮源码/脚本/文档已审、1,068 项无关或生成产物跳过；生产三个候选增量另外按基线差异审查，无确认的阻断问题。该范围覆盖率不能作为全仓质量结论。

## 4. 未完成项

- **真实标准正文入库与固定版本读回仍未验收。** 本轮只修复发送前的内容；上一阶段实际固定版本 batch 没有 body，独立 content 接口 403。envelope 中保存了相同文本不等于中台 `/body` 已可读，不能把响应标志改成 true。
- **域名标签仍缺正式搜索链路接入。** 只读检查确认正式 middle-live 冻结包没有 `google_serp_domains.py` 或新实时 `google_serp_query.py`。独立 Tranco 日更已上线，但不能因此宣称结果已携带 Tranco/35 域 UGC 标签并完成中台读回。
- **正常真实 US/en 8 秒、首页失败真实 5 秒与零 Credits、Top20 完整率、PAA/AIO/GEO、100 词与缓存真实计费、50 美元全通道硬预算、千条真实新采仍未完成。** 详见总需求，不因为本次三文件发布关闭这些门槛。
- 现有站点 Key 过期与中台 content 权限是两项独立限制。本轮没有擅自续期、改权限、采购通道或绕过验证码；继续公网验收需要现有 Key 的明确续期授权及中台管理员开放对应固定版本正文读取权限，不需要重发密钥。
