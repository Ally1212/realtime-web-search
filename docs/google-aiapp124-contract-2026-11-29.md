# AIAPP-124 正式契约兼容修复与复验（2026-11-29）

同日后续：公开 API 图片契约与独立 Tranco 日更见 `docs/google-aiapp124-public-api-tranco-2026-11-29.md`；用户提供的站点 Key 已确认匹配正式配置，但原有效期已过。整体仍未通过。

## 结论

已使用用户明确授权的凭据登录 Marsyoo 内部文档，取得正式 OpenAPI，修复并发布 LiveQuery 响应兼容问题。**AIAPP-124 整体仍未通过**：实际固定版本标准正文读取返回 403，真实时延、积分、完整模块和千条新采等门槛不能据此算通过。

凭据只用于获准登录，没有写入此文档、仓库或发布包，也没有导出浏览器会话或把网页管理员身份配置进采集器。网页内部文档授权不等于 Gateway 管理权限或 Consumer 正文读取授权；已登录页面只读请求 `/v1/admin/platform-routes` 仍为 401，没有修改路由、数据集、Key 或 entitlement。

## 正式契约与真实探测

正式资料：`https://www.marsyoo.com/internal/llms-full.txt`、`https://www.marsyoo.com/openapi.yaml`。内部文档 Snapshot 为 `cb778c9d73b858b3308d73f94cc3c274874f996ddafea24a1237846d079935ba`。

1. `CreateLiveQueryRequest.dataset_id` 已 deprecated，但正式说明仍支持显式传入；`LiveQuery`、`LiveQueryPlatformRun` 不定义该响应字段。旧客户端把响应缺少 dataset 当成协议错误，会拒绝真实 succeeded 查询。
2. 批量固定版本正文在 `POST /v1/versions/batch-get` 响应项的 `/body`，而非 `/version/body_text`。独立端点为 `GET /v1/documents/{document_id}/content?version_id={固定版本}`。版本号不能省略，current metadata 不能代替固定版本正文。
3. UTC 03:37:54 使用现有独立 Consumer 对真实历史查询只读探测：query、results、document、batch version 均为 200；显式 `include_body=true` 后版本响应仍无 `/body`，同一选定固定版本的 `/content` 为 **403**。这证明当前读取路径受权限拒绝，不能据此推断标准正文一定未保存，也不能假装已成功读回。选定版本来自历史 document 的 current ID，随后以显式 ID 固定；不冒充原查询终态回执中的原始版本。
4. 首次探测过快，后两次只读请求返回 429；随后以 3 秒间隔重新执行，区分真实 403 与限流，不轮换凭据或绕过权限。证据仅保存状态、身份和字段存在性，不保存实际正文。

已审阅的正式 OpenAPI 没有为项目的 5/1/2 Credits、24h 缓存收据及共享 50 美元真实成本提供足够验收接口；这不是“平台绝对不支持”的结论，仍需维护方的正式实现与权限依据。没有填充默认免费价或编造收据。

## 修复边界

`MiddlePlatformClient._live()` 接受正式契约中未返回 dataset 的生命周期响应；如果旧接口明确返回 dataset，仍要求与配置一致，null、空字符串及其他 dataset 均拒绝。显式请求 dataset、query/run/task/source 身份检查保持不变。

查询状态不证明数据集或持久化：响应不补造 `dataset_id`，`download_ready=false`、`readback_verified=false` 保持不变。Collector `task_spec()` 仍验证真实领取任务的 dataset/source，Consumer `results_page()`、固定版本读回仍验证文档范围。新增回归覆盖缺字段兼容、显式范围冲突、错范围文档和领取任务，以及 succeeded 不直接解锁下载。

质量文档、读回测试和合成质量 oracle 改用正式 `/body` 路径；没有用测试记录充当真实千条样本。质量工具继续在缺正文时失败，不从 platform payload 的 snapshot 文本补造标准正文。

## 实际发布

以服务器各自原包为基线，只修改两个冻结目录的 `middle_platform_client.py`，每个都是同一处条件表达式修改：

| 切片 | 正式目录 | 发布前 SHA-256 | 发布后 SHA-256 |
| --- | --- | --- | --- |
| middle | `/home/azureuser/searchflow-releases/web-live-deadline-delivery-20261119/realtime` | `753702c8f7cce5f6705dac1e5d1211567f9072794ceae31cd8708ba5bef0820d` | `1ec0e0738bf3a801fdd04f7e651289ff5b1b3f0049d01c07c4d39e9f316b3fec` |
| web | `/home/azureuser/projects/google-workbench-backend/code/realtime` | `f6927c6068eb91f9caf07ac82c360dc7e0a22de1da47d8b7dd8fec6d16b20991` | `4a88ead2c57605523d12145538efccd05dbfea1597ffefb245cbc48894346f54` |

本地冻结包：`output/aiapp124-contract-20261129/`；服务器：`/home/azureuser/projects/google-workbench-backend/state/aiapp124-contract-20261129`。安装器增加固定 `live_contract` 单模块切片。安装前双切片 CAS/compile 预检通过；停服务后再次检查无在途，再备份及安装。安装后双切片 `--rollback` 只读预检均通过，未实际回退。

仅停止并恢复以下三个容器：

- `searchflow-middle-live-1`：UTC `03:47:35.475119493` 启动。
- `google-workbench-backend-web-1`：UTC `03:47:37.199078872` 启动。
- `google-workbench-backend-prd-1`：UTC `03:47:37.871152308` 启动。

没有整树覆盖，也没有发布候选实时/预算整包。普通 worker、News、Trends、OpenSERP 未重建或重启。两次部署准备因服务器 state 父目录不可由普通用户遍历而失败，随后按已有 sudo 权限执行同一目录操作；此前没有替换正式模块。

回退需先停止上述三个服务、确认无在途，再分别执行：

```bash
sudo python3 <release>/install.py --release <release>/middle --target <middle目录> --rollback --apply
sudo python3 <release>/install.py --release <release>/web --target <web目录> --rollback --apply
```

之后恢复三个服务并复验 health/查询。`<release>` 是上述服务器 release 路径；备份或线上摘要变化时拒绝覆盖，不能强行回退其他人的后续修改。

## 验证

1. 新用例先红：两个缺 dataset 的正式响应场景均在旧 `_live` 抛错。修复后当前相关回归 **88 passed、118 subtests passed，0 失败、0 跳过，65.59 秒**。首次直接调用 pytest 入口因项目根目录未进入模块搜索路径而有两个 collection error，改用 `.venv/bin/python -m pytest` 后完整重跑；没有删除测试或修改生产依赖来凑通过。
2. 两种线上依赖环境分别加载各自候选，7 项契约回归均通过。首次冻结测试脚本在 `/tmp` 启动缺少 `/app` 模块路径，补齐测试进程的工作目录搜索路径后重跑通过；不是生产 import 故障。
3. 安装后对**实际正式模块**分别执行 7 项相同隔离回归，两容器均通过；请求使用 Mock，没有新增采集、入库或额度写入。Web `18093`、PRD `18096` health 均 200。
4. UTC `03:48:33`，正式运行器使用原 Consumer 和已发布客户端读取真实历史 query，成功接受无 dataset 的 succeeded 响应，并从 results 读取 1 条实际文档且通过 dataset/source 检查。仍明确 `download_ready=false`、`readback_verified=false`，不是标准正文或新实时搜索验收。
5. 发布前、停止后与 UTC `03:48:59` 快照：SERP 请求 **74,533**，图片成功历史 7，客户在途、Direct 在途、有效页 lease 均 0。连续采集、出版社正文、旧 Whale 上传/领取全部 false；生产生效页数 11、中台启动 11 页/每批 11、普通 worker 11 页/每批 3 不变。
6. UTC `03:49:37` 真实 HTTP 再验：客户 `/v1/search` 图片准入为 410/`google_images_retired`，本次 0.0192 秒；网站 `/api/quick-request` 同码，本次 0.0511 秒。同一测试账号 usage 深比较不变；历史图片读取、CSV、JSONL 均 200，5 条原记录与导出逐条深比较一致。这不是中台 Credits 零扣费证据，也不是正常 Web 8 秒验收。首轮误从中台运行器调用默认 8091 端口连接被拒，随后从实际 Web 容器完整重跑，无需修改生产配置。
7. 先前全仓仍有 18 项失败及 1 项 skip，原因见上一阶段记录。本次没有重跑全仓，不宣称全仓全绿，也没有触发公司 CI；没有公司报告直链。仓库仍有大量既有改动，未提交或推送。

OCR delegate 已执行 preview/rule，人工审查本次 8 个源文件/测试/文档及发布差异。preview 970 个可审文件中仅 2 个属于本次范围；其余 968 个记录为范围外跳过，另 6 个本次测试/文档因 OCR 默认过滤而补充人工审查。不把这次窄范围审查称为全工作树审查。证据在 `evidence/review-checklist.json`。

## 继续条件

- 需要中台维护方提供可处理现有 Consumer 固定版本标准正文 403 的维护入口，并核验获准 `validation_raw` 数据集及配套 Collector/Consumer 范围。不能把网页登录密码当作这些授权，也不需要在聊天再次提供密码或 Key。
- 正常 US/en 8 秒、首页验证码 5 秒失败且真实零 Credits、PAA/AIO/GEO、缓存与计费、Tranco 日更和真实千条新采仍按原需求验收。本次只读历史查询成功不能替代这些门槛。
- 登录与取得正式契约这两项已解决，不再把“无法登录文档”作为阻塞理由。
