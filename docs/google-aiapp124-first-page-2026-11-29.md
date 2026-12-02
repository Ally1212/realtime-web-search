# AIAPP-124：首页安全补丁发布与验收（2026-11-29）

## 总体结论

**首页失败后禁止交付后页的最小安全补丁已发布，AIAPP-124 整体仍未通过验收。** 本轮没有进行新的真实 Google 搜索，没有将模拟验证码测试、本地额度或中台 succeeded 状态当作真实时延、真实 Credits 或标准正文持久化证据。

海外 Plane 本轮重新只读查询：AIAPP-124 仍为 Todo、高优先级、无截止日。需求仍是美区英文正常搜索 8 秒直接返回、Top20 标准正文完整率 ≥98%；模拟首页验证码时 5 秒明确失败、不扣积分、不返回后页替代结果，另须补 PAA、联想、AIO、Trends、GEO 与全搜索每日 50 美元硬预算。

完整需求见 `docs/google-aiapp124-implementation.md`。上一轮公开 API 图片退役与独立 Tranco 日更记录见 `docs/google-aiapp124-public-api-tranco-2026-11-29.md`。

## 1. 本次确认和修复的问题

从实际生产冻结目录读取源文件，而不是以本地工作树推断线上状态：

`/home/azureuser/searchflow-releases/web-live-deadline-delivery-20261119/realtime`

生产基线缺少 `check_web_first_page`。`check_collection` 原先只要求任意页成功；初始 discovery 在客户 11 页任务下可继续处理后页，恢复逻辑也没有首页失败保护。因此首页 CAPTCHA/403、后页成功的组合可能被当成有效结果交付，不能仅凭此前本地测试宣布这一需求已上线。

本次从生产基线生成 5 文件白名单切片，没有直接覆盖整个脏工作树：

1. `live_collection.py`：恢复前、恢复后和交付前检查首页；首页 CAPTCHA、403、空结果或明确地区失败安全侧拒绝，缺首页但有后页的记录不得交付。错误固定为 `serp_page1_blocked`，加入已有终态失败处理。
2. `discovery.py`：客户搜索首页 CAPTCHA/403 等明确失败不更换代理重试，也不进入后页；首页空结果同样安全侧失败。
3. `serp_worker.py`：仅为客户私有 Google Web 任务启用首页门槛，不改变普通持续采集的既有策略，也不启动持续采集。
4. `middle_live_runtime.py`、`middle_direct.py`：网站与平台两条入口恢复已有任务时，先检查已存首页失败，再决定是否发起新的上游采集。

首页成功后仍允许正常采集后页并保留真实页码；此次修复不是一律禁止第 2 页，也没有把普通深采从 11 页改成单页。地区失败码的拒绝保护不代表真实出口地区校验已成对上线。

## 2. 发布与回退

最终 release：

`/home/azureuser/projects/realtime-web-search-openserp/state/aiapp124-first-page-20261129-r2`

目标仍为上述正式冻结目录。安装器增加固定 `first_page` 白名单切片，采用逐文件摘要 CAS、编译预检、完整备份、安装回执和只读回退预检。只停止并恢复 `searchflow-middle-live-1`；Web/PRD、News/Trends、普通 worker 和 OpenSERP 六个相关服务未重启。没有覆盖生产 `product.py`、`web.py`、`middle_ingest.py` 或整包实时/预算候选。

首次发布的正式验证脚本没有显式设置 `PYTHONPATH`，误导入镜像内同名第三方 `realtime` 包；脚本失败触发自动回退并恢复服务。修正为 `PYTHONPATH=/app` 且强制核对每个模块实际路径后，在独立 r2 目录重新发布并验证。初次失败和回退回执保留，不以预检通过替代正式安装后验证。

回退时先确认无在途并停止该中台运行器，再运行：

```sh
python3 <release>/install.py --release <release>/release --target <正式冻结目录>/realtime --rollback --apply
```

随后恢复运行器、核对开关、页数、业务快照及健康。若线上摘要发生他人修改，安装器拒绝覆盖；不能用整包回滚恢复已经退役的图片新采或旧自动采集开关。

最终文件 SHA-256 见 `output/aiapp124-page1-acceptance-20261129/release/manifest.json`；正式模块的实际加载路径和摘要另见 `evidence/runtime-final.log`。

## 3. 验证及证据边界

- 生产基线红测试：12 failed、2 passed；同一组首页交付、停止后页、禁止代理重试、两入口恢复、失败终态测试能检测缺口。冻结候选的对应测试全部通过；基线与候选保留于 `output/aiapp124-page1-acceptance-20261129/`。测试通过环境变量选择明确的源目录，不修改实际生产状态。
- 最终本地定向回归：**138 passed、29 subtests passed，0 failed、0 skipped**。包括本次冻结候选首页测试、安装/回退，以及隔离 PostgreSQL 下的 HTTP、失败结算、租户隔离、幂等、取消和固定版本校验相关回归。数据库仅使用本任务 `127.0.0.1:55474`，未连接生产数据库跑测试。
- 正式镜像依赖预检与安装后验证均执行 8 项运行时安全测试；正式复验明确从 `/app/realtime` 加载五个文件并匹配发布摘要。上游、平台和结算调用在这些运行时测试中模拟；不是新的真实搜索或真实中台 Credits 退款凭据。
- 隔离 HTTP 集成中的模拟首页验证码可在 5 秒内明确失败且本地额度为零；**不能把它外推为生产端到端 5 秒或真实 Credits 验收通过**。真实正常 8 秒、真实标准正文和计费仍独立未通过。
- 首次较宽本地回归有 1 项因导入 Web 时读取默认本机 5432 而失败；明确设置 `DATABASE_URL` 和 `TEST_DATABASE_URL` 为隔离实例后重新运行通过，未改业务断言掩盖失败。未触发公司 CI，没有公司报告链接；也没有本轮全仓通过的声明。

最终生产快照：SERP 请求 **74,533**、图片成功历史 **7**、网站/平台/分页在途均 **0**；自动持续采集、出版社正文、旧 Whale 上传和领取均 false。生效页数 11；正式中台启动 11 页、每批 11。安装前后业务快照一致，六个无关服务的启动时点及重启计数一致，正式中台运行器运行中且 OOM=false、RestartCount=0。

UTC 05:37:31 再次只读复验上述状态不变，8 项正式运行时测试再次通过，Web/PRD 健康路径为 `/healthz`。本地隔离 PostgreSQL 在测试后已停止；未启动 Redis，也未清理或删除业务数据。OCR delegate preview/rule 后仅审查本轮切片、测试、发布脚本和文档，审查清单明确排除其余脏工作树；不作全仓审查结论。

## 4. 重新核验后仍未关闭的门槛

UTC 2026-11-29 05:18:35 的只读 Consumer 复查：历史 live query、results、document 均 200；固定版本 batch-get 200 但没有正文；独立固定版本 content 接口仍 **403**。历史 query 的 succeeded 状态不能证明标准正文可读，也不能用平台 payload 拼造正文以通过质量门槛。证据为 `evidence/content-probe.json`。

现有站点 API Key 与生产配置匹配但已过期；本轮没有续期、换 Key 或扩权。公网该 Key 验收仍需要明确的续期授权；不需要用户再次发送凭据。中台固定版本标准正文读取和真实 Credits 流水则需要对应平台权限，两者不能互相替代。

正常 US/en 真实结果 8 秒、首页失败生产端到端 5 秒/真实零 Credits、Top20 完整率、真实 PAA/AIO/GEO、100 词 batch/24h 缓存计费、全通道 50 美元硬预算和千条真实新采仍未完成。独立 Tranco 日更和本次首页补丁不是这些指标的替代证据。本轮没有改 Plane 状态或回填评论，没有提交、推送或采购新通道。
