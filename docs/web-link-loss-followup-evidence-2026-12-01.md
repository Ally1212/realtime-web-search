# Google Web 链接损失的本地证据复核

2026-12-01。**11 月 17 日夜跑的单次产量没有一路下降，正式开跑前的独立网站样本已出现成功页仅保存 1–4 条。** 11 月 22 日两轮短时实时复测的 62 个成功页中，每页的上游与保存差额都恰好等于该页未解析的 `/goto` 次数。代理冷却确实存在，也可能影响调度或解析。夜跑缺少逐跳状态和同一出口的时间序列，仍无法量化冷却、等待页或超时各自造成的损失。

范围为本地历史文件与已有 Git 对象，时间统一用 UTC。未联网、查询数据库、重跑采集或执行存档中的部署、探针和回放脚本。下文分别使用搜索页尝试、链接出现次数、历史去重新增和单任务交付文档四个口径。

## 1. 11 月 17 日夜跑及同日先行样本

1. **夜跑只有搜索请求级的错误分布。** 11 月 17 日 10:17:22 起运行，最后 Web 请求在 18:54:26 完成，对应新加坡时间 11 月 17 日 18:17 至 11 月 18 日 02:54。Web 持续供给为单页，同期另有独立来源任务。9,312 次 Web 请求中 8,652 次成功，保存 27,727 条出现、22,181 个历史新 URL。660 次失败包括 353 次 CAPTCHA（HTTP 429）、139 次其他 429、87 次 403、55 次 `openserp_proxy_connect`（502）和 26 次 `google_timeout`（504）。这些是整页分类，无法记作 `/goto` 的 HTTP 分布或跳转超时。夜跑文档中的 10 秒跳转预算属于 News。最终故障记录为监督程序 `Argument list too long`，对应另一个停机问题。[原运行说明](searchflow-overnight-2026-11-17.md#L8) · [夜跑审计](../output/overnight-20261117/final-audit.json#L2) · [请求级错误](../output/overnight-20261117/final-audit.json#L320) · [保存量](../output/overnight-20261117/final-audit.json#L399)
2. **夜跑自身已有反向波动。** 原审计的 UTC 12:00、13:00、14:00 三个完整小时，`reported_new / successful` 依次为 1,786/792＝2.255、2,916/1,267＝2.301、3,487/1,227＝2.842。13:00 到 14:00 成功次数减少，单次报告新增和总报告新增均回升。这些是按自然小时的请求自报新增，不能代替逐小时历史 URL 注册表归因。期间的词、槽数、出口和上游状态未固定，因此这组回升只反驳单调下降，无法估计冷却造成的净损失。[12:00 桶](../output/overnight-20261117/final-audit.json#L145) · [13:00 桶](../output/overnight-20261117/final-audit.json#L173) · [14:00 桶](../output/overnight-20261117/final-audit.json#L201) · [并发阶段结算](searchflow-overnight-results-2026-11-18.md#L19)
3. **夜跑前另有可定位的低产与顺序样本。** 11 月 17 日 09:01:29–09:40:34 的独立网站验收早于夜跑，103 个成功页、20 次搜索页 403。一份固定版本读回中的 10 个页快照在 09:36:50–09:38:05 完成，每页保存 1–4 条。第 1 页保留源排名 1–4，第 8 页保留 71、72，第 10 页仅保留 91。该快照内 10 页可见排名均从各页起始位连续保存。快照只有已交付的出现记录，缺少该页上游原始行和逐跳结果，无法判定后排由 Google 少给、解析后丢失，还是其他过滤所致。它只证明夜跑开始前，另一条实时路径已能观察到同类低保存量和前缀形态。[先行验收](../output/middle-web-medium-20261117/README.md#L11) · [开始与结束时间戳](../output/middle-web-medium-20261117/probe-result.json) · [固定版本 `record.page_observations[].occurrences`](../output/middle-web-medium-20261117/random-full-readback.json)

## 2. 11 月 22 日实时复测的损失位置

两轮均申请 100 项、实际搜索第 1–11 页，审计中的尝试全部为新采集。首轮已经部署了页级恢复，收尾原因为 `page_budget_exhausted`。第二轮发生在等待页相关发布之后，达到 `max_items_reached`。两轮是不同任务、不同时间、不同上游响应及出口样本，按同一页码比较只降低页深差异。

| UTC 请求完成区间 | 搜索页 HTTP 200／403／429 | 上游出现 | `/goto` 出现 | 解析得到目标 | 标准保存 | 保存／成功页 | 固定版本读回 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 07:30:04–07:37:30，首轮 | 41／3／8 | 317 | 297 | 90（30.30%） | 110 | 2.68 | 75 |
| 07:45:01–07:54:13，第二轮 | 21／1／2 | 172 | 163 | 143（87.73%） | 152 | 7.24 | 100 |

两轮均逐页验证 `observed - saved = wrapped - resolved`，汇总分别为 207 和 20。成功页平均上游数仅从 7.73 到 8.19，平均标准保存从 2.68 到 7.24。比较每个页码，第二轮任一成功尝试的已解析包装数均超过首轮该页的最高值。例如第 2 页前后每次上游均为 10 条，首轮四次只解析 3、2、2、2 条，第二轮两次各解析 7 条。两轮从提交到收尾分别为 467.34 和 575.97 秒，因此每成功页保存更多也没有直接证明端到端更快。75 和 100 是各任务内文档数，历史新增量需另计。[首轮逐页审计](../output/web-live-recovery-20261122/first-audit.json) · [第二轮逐页审计](../output/web-live-recovery-20261122/final-audit.json) · [首轮任务事件](../output/web-live-recovery-20261122/google_web.jsonl) · [第二轮任务事件](../output/web-live-recovery-20261122/google_web_final.jsonl) · [首轮固定版本](../output/web-live-recovery-20261122/first-fixed.json) · [第二轮固定版本](../output/web-live-recovery-20261122/final-fixed.json)

出口汇总分别匹配 41、21 次，并分别计出 41、21 个不同出口标识。首轮 11 个页码、第二轮 10 个页码分别观测到至少两个出口。低解析率出现在搜索出口分散的短样本中，削弱了「只有某一个搜索出口异常」的解释。主审计的 `network_metrics` 两轮都是零行，补充出口文件只有汇总，没有把每条 `/goto` 的出口和结果相联，也不记录出口此前已用多久、是否处于冷却。可见的是后续搜索尝试的出口多样性，无法给夜跑或逐跳做代理归因。[首轮出口汇总](../output/web-live-recovery-20261122/first-exits.json) · [第二轮出口汇总](../output/web-live-recovery-20261122/final-exits.json)

## 3. 逐跳 HTTP、等待页、超时和排名的证据边界

| 问题 | 已保存证据与可支持的判断 |
| --- | --- |
| 单个 `/goto` 的 HTTP 状态 | 涉及夜跑、11 月 18 日单份响应实验和 11 月 22 日复测的本地审计均只显示搜索请求级 HTTP 状态或链接计数。复测成功页中可查 `observed/wrapped/resolved/saved`，未找到逐跳 HTTP 状态、`Location`、响应 HTML、异常类别或逐跳开始和结束时间。因而 207 和 20 只能按「未得到目标的包装出现次数」使用，无法拆分成 200、403、429、超时等。11 月 22 日 Git 的 mock 用例明确构造了单跳 302 成功及 429 丢弃，这是受控证据。[复测审计](../output/web-live-recovery-20261122/first-audit.json) · [固定版本证据字段](../output/web-live-recovery-20261122/first-fixed.json) · 本地 `git show 371fbdd:tests/test_free_google.py`，第 112 行。 |
| HTTP 200 等待页 | 旧冻结副本读取 301/302/303/307/308 的 `Location`，其他状态或 `RequestException` 返回空。11 月 22 日提交 `371fbdd` 新增对符合约束的 HTTP 200 HTML `meta refresh` 的处理，同一代理下一次请求可取得 302。mock 回放构造了 3 秒等待指示及一个 302，`sleep` 被替换，验证的是分支行为。发布后的真实页级保留率上涨与该机制相容，现有归档没有真实逐跳 200 HTML 可核实发生频次，也无法确认有多少上涨来自等待页兼容。[旧冻结副本](../output/maps-commercial-20261112/frozen/realtime/free_google.py#L176) · [发布回执](../output/web-live-recovery-20261122/goto-deployment.json) · 本地 `git show 371fbdd:tests/test_free_google.py`，第 141 行。 |
| 逐跳超时与预算耗尽 | 旧解析器每个包装链接串行发请求，每次 `timeout` 参数取配置与 15 秒的较小值。11 月 22 日等待页提交又将搜索开始前生成的页级截止传给串行解析，前面消耗时间可让后续包装链接尚未发请求就返回空。更晚的 11 月 22 日回放记录「3 个链接在旧截止后解析成功」，后续真实 41 次搜索的 31 个成功页中 `resolved_after_search_deadline` 则均为 0。前者验证预算机制可造成丢失，后者没有观测到晚解析成功，也无法数出超时、预算未发起或失败请求。[旧逐跳调用](../output/maps-commercial-20261112/frozen/realtime/free_google.py#L176) · [期限改动回执](../output/web-redirect-yield-20261122/deployment.json) · [期限回放](../output/web-redirect-yield-20261122/production-replay.txt) · [同日稍晚真实审计](../output/web-redirect-yield-20261122/diagnostic.json) · 本地 `git show 371fbdd:realtime/free_google.py`，第 188、328、401 行。 |
| 丢失是否集中在后排 | 11 月 22 日第二轮 21 个成功页中 17 页恰好解析了 7 个包装链接。该计数没有保留成功／失败入口的逐条排名，因此无法把「7」解释成前七条、硬截断或统一超时。11 月 30 日离线模拟对同一批 9 个包装链接做串行与并行比较，排名保持，中位数从 1.1223 秒到 0.3831 秒，证明串行解析可以单独产生延迟。它没有测夜跑真实排名分布。夜跑若要检验顺序，需要按请求将已有上游投影的原 URL／rank 与已存 `redirect_link`／rank 配对，逐跳原因仍需独立日志。[第二轮审计](../output/web-live-recovery-20261122/final-audit.json) · [11 月 30 日离线计时](../output/aiapp124-latency-20261130/controlled-redirect-timing.json) · [字段映射](../realtime/serp_fields.py#L114) |

**版本核对。** 两份 11 月 22 日发布回执表明原持续采集 worker 未变，等待页发布仅列出实时服务的 `free_google.py`。分别用本地 Git 对象复算该文件 SHA-256，`5a665c3` 得 `987fa003…`，`371fbdd` 得 `774ecb3a…`，回执对应为 `668bfaa5…` 和 `27d3471c…`。本地未找到与这两份回执哈希相符的源码副本。提交可用于解释相关机制，无法按文件字节确认两次现场进程完整实现或排除其他差异。[首轮发布回执](../output/web-live-recovery-20261122/deployment.json) · [等待页发布回执](../output/web-live-recovery-20261122/goto-deployment.json)

## 4. 11 月 18 日后续 11 页连续实验的代理证据

- **代理可用量紧张有直接证据。** 单份响应实验为 11 月 18 日 10:53:00–11:53:00、18 槽、11 页，766 次尝试、639 次成功、2,135 个历史新 URL。11:48:02 在 64 个兼容端点中，ready 1、cooldown 36、quarantined 20、spacing 7，最小间隔 60 秒。当时 `google_openserp` 和 `google_web` 却都记为 `healthy`，且无熔断截止或预约前置等待。这个快照证明端点库存与可立即用的容量不同，无法据此倒推夜跑的端点、逐跳 403 或每次少存几条。[实验窗口和设置](../output/web-single-response-20261118/manifest.json#L2) · [截止审计](../output/web-single-response-20261118/audit.json#L5) · [代理快照](../output/web-single-response-20261118/proxy-capacity-snapshot.json#L2)
- **同一设置窗口内，成功请求数和耗时均有反向波动。** 600 秒分桶的前五段成功请求数为 134、116、102、131、72，第 4 段从 102 回升至 131，同期整页 403 从 10 增到 26。请求耗时 P50 为 20.814、14.388、12.890、17.151、10.070 秒。最后另一个桶只覆盖约 9 秒。分桶没有逐跳信息或每成功页新增数。按页码汇总，第 1 页为 227/61＝3.72 个历史新 URL／成功页，第 11 页为 218/62＝3.52，高于第 9 页的 171/57＝3.00。页码汇总也没有控制词样本和重试，不能用于检验页内低排名链接的丢失。[600 秒分桶](../output/web-single-response-20261118/production-timing.json#L2) · [页码汇总](../output/web-single-response-20261118/audit.json#L27)

冷却与隔离限制了后续窗口的瞬时可调度容量，11 月 22 日的链接计数则直接定位到搜索成功后的损失环节。两条证据可以同时成立。11 月 17 日夜跑的逐跳原因、损失偏向哪些排名、代理是否加剧解析失败，现有本地记录均不足以定案。
