# Google 跳转等待页：线上版本核验与最小补丁

2026-12-01。普通采集和 Web／PRD 自带的解析器已补齐 Google 跳转等待页兼容。网站默认使用的 Google Web 中台运行器此前已支持等待页和并行解析。

## 1. 发布前加载的版本

使用容器里的模块导入路径、文件 SHA-256 和挂载路径核验，没有以本地源码推断线上版本。[正式模块快照](../output/google-goto-backport-20261201/runtime-before.json)

| 正式入口 | 等待页支持 | 并行解析支持 | 当前 `free_google.py` SHA-256 |
| --- | --- | --- | --- |
| 普通采集 local-worker | 无 | 无 | `11982ebb2c3ce122c72747feaf91f3ffc8121c770cc55818707bdd69d34a1069` |
| Google Web 专用 middle-live | 有 | 有 | `5a439077ecb252da934202a15b7808bfe637471de764beaa154137f805ac8150` |
| Web／PRD 自带模块 | 无 | 无 | `23458c8d3b905ec3882b3bcaf7d4ae03fbab28603464965fa5d02156d19138ef` |

Web／PRD 自带模块存在旧代码，不等于网站 Google Web 任务一定调用它。既有网站默认中台路径由专用 middle-live 采集。[已发布链路](searchflow-middle-first-integration-2026-11-11.md) · [11 月 30 日并行补丁](google-aiapp124-implementation.md#google-web-跳转并行解析发布2026-11-30)

采集开关关闭，publisher 正文关闭，旧 Whale 上传及领取关闭；11 页配置保留。正式快照请求 74,544、站点 used 973、reserved 0，三类在途均 0。这些是检查时点状态，不据此改动额度或启动采集。[业务快照](../output/google-goto-backport-20261201/business-before.json)

## 2. 本次最小修复

新增 `scripts/build_google_goto_backport.py`，从正式基线生成候选，只替换 `_resolve_google_goto`、新增 `_google_goto_refresh` 并补一个 `re` 导入。兼容方法来自本地现有已测试实现。使用源码 SHA-256 拒绝基线漂移，以 AST 校验其他方法不变。工具只生成文件，没有安装和重启功能。

等待页仅认可符合既有约束的 HTML 指令：在同一 Google 域的 `/goto` 入口等待后继续，最多两次请求，单次等待上限 12 秒且受解析总预算限制。不会请求目标网站正文、跟任意外站刷新、绕过验证码或在 429 后反复重试。普通采集仍沿用原有串行执行与 URL 安全校验，没有把整包实时 API 或预算候选覆盖到旧 worker。

Web／PRD 自带模块使用同范围补丁，网站任务归属及中台契约沿用原配置。候选和摘要分别位于：

- `output/google-goto-backport-20261201/candidate/worker_free_google.py`，候选摘要 `cf372766585db2f53727b5192109362fa08e6c6292b9b774a8327f72f60cf7ac`。
- `output/google-goto-backport-20261201/candidate/api_free_google.py`，候选摘要 `eea7d2d0eb65ed362f34abb3734f410255427194c4e431ae034e3d214d4aa910`。

## 3. 验证与边界

新增端到端适配器回归：模拟同次搜索返回 9 条结果，前三条直接跳转，后六条先返回等待页。普通采集与 API 两个正式基线均只留下 3 条，候选留下全部 9 条，并逐项验证目标网址、原始跳转、标题摘要及原始名次。还覆盖重复等待不循环、恶意刷新地址、预算不足、内网目标拒绝和 429 不重试。[回归用例](../tests/test_google_goto_compatibility.py)

1. 本地基线每组 3 failed、3 passed，缺口能被测试检测。两个候选分别 6 passed、5 subtests passed。
2. 正式镜像 `4947b1c1…`、各入口实际冻结依赖、`--network none` 环境分别执行相同基线／候选测试。基线均按预期暴露 3 个失败，候选均通过 6 项。每组检查实际模块路径及摘要，未将主机工作树误作正式代码。[镜像对照日志](../output/google-goto-backport-20261201/production-image-tests.log)
3. 本地兼容性、候选生成、采集、发现、中台消息、首页验收、标准正文相关回归 135 passed、67 subtests passed，无失败或跳过。外部服务调用有模拟，不是新采集的产能或时延验收。[回归日志](../output/google-goto-backport-20261201/local-regression.log)
4. 结束时重新导入四个正式容器的模块，代码摘要、启动时点和重启次数均与开始时一致；业务请求、额度、关闭开关及三类零在途状态一致。测试时曾因上传归档的本地相对路径错误漏带用例，随后单独补齐用例才运行镜像对照，没有因此修改正式文件。[模块复验](../output/google-goto-backport-20261201/runtime-after.json) · [业务复验](../output/google-goto-backport-20261201/business-after.json)

## 4. 正式发布

按用户授权，仅替换普通采集和 Web／PRD 两套冻结代码中的 `free_google.py`。部署检查了源文件摘要、实际容器挂载、业务开关和在途情况。保留原文件备份并验明回退可执行。重启了 local-worker、Web、PRD，两个本机健康入口恢复正常，中台运行器的代码和启动时间保持原样。[发布回执](../output/google-goto-backport-20261201/release.log)

发布前后，数据库均为 74,544 条 SERP 请求，站点额度 used 973、reserved 0。持续采集、正文、旧 Whale 上传和领取保持关闭。Valkey 保留了 72 条休眠中的自动采集任务，可运行队列和活跃手动任务均为 0。[业务快照](../output/google-goto-backport-20261201/business-release-after.json) · [队列快照](../output/google-goto-backport-20261201/queue-after-release.json)

发布当轮在独立 PostgreSQL 环境复跑 143 项测试、67 个子测试，全部通过。普通采集和 API 正式镜像中的两个已安装版本分别通过 6 项断网回归。模拟的同次搜索含 9 条结果，两个旧版本各保留 3 条，两个新版本均保留 9 条且排名一致。[本地回归](../output/google-goto-backport-20261201/release-local-regression.log) · [普通采集镜像验证](../output/google-goto-backport-20261201/worker-installed.log) · [API 镜像验证](../output/google-goto-backport-20261201/api-installed.log)

## 5. 单关键词前 11 页实测

2026-12-01 新加坡时间 15:58:52，由普通采集入口启动一次性任务。关键词 `urban heat island mitigation strategies`，US／en，Google Web／OpenSERP，预算第 1–11 页。任务 `15c1716a-86d0-43ec-8d07-2e73bffabf88`。[启动参数](../output/google-goto-backport-20261201/keyword-start.json) · [逐页读回](../output/google-goto-backport-20261201/keyword-final.json)

| 页码 | 上游结果 | 其中 Google 跳转 | 解析为目标地址 | 保存结果 | 历史去重新增 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 9 | 9 | 7 | 7 | 7 |
| 2 | 10 | 0 | 0 | 10 | 10 |
| 3 | 9 | 9 | 7 | 7 | 7 |
| 4 | 9 | 9 | 7 | 7 | 7 |
| 5 | 9 | 9 | 7 | 7 | 6 |
| 6 | 9 | 9 | 7 | 7 | 6 |
| **合计** | **55** | **45** | **35** | **45** | **43** |

成功的 6 页均为实时请求。45 条保存结果对应 43 个规范化网址，43 个均为历史新增。保存结果的原页码和名次逐条匹配上游；成功解析的跳转保留原地址，目标地址可直接交付。另有 10 条未取得目标地址，集中在这 5 个跳转结果页各自的最后两条，现有日志无法判定逐跳失败原因。

第 7 页于 16:01:57 返回搜索页 HTTP 403，距启动约 3 分 05 秒。原有 30 分钟冷却将下次请求排到 16:31:57，超出本次设定的 10 分钟重试窗口，所以结束测试并移除该任务的延迟队列项。第 8–11 页无请求，真实验收覆盖 6 个成功页。收尾核对请求总量增加 7 条，队列和三类在途检查通过，持续采集仍关闭。[停止记录](../output/google-goto-backport-20261201/keyword-stop.json) · [收尾快照](../output/google-goto-backport-20261201/business-after-keyword.json)
