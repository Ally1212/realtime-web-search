# Web 链接发现与时间兼容适配

## 为什么原任务卡住

原任务要求证明“网页在指定时间内发布”。Google 搜索结果常无可信发布时间，搜索卡片上的日期也不保证是首次发布。因此，11 页采完、拿到有效网址，并不能自动证明发布窗口完整。不能用采集时间冒充发布时间来消除失败。

当前业务改为“发现并交付此前未交付的有效链接”，不是“监测刚发布的文章”。中台不修改；使用现有任意对象载荷保存独立时间语义。

## 显式启用

创建正式关键词订阅时传入：

```json
{
  "source_platform": "google_search",
  "resource_kind": "keyword",
  "keyword": "OpenAI",
  "sync_mode": "incremental",
  "max_items": 1,
  "options": {"web_mode": "link_discovery"},
  "interval_seconds": 180,
  "required_capabilities": ["identity"]
}
```

必须有中台正式 `spec_id`、`schedule_id`，采集端显式启用 `SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED=1`。省略 `web_mode` 仍走原发布窗口模式。每轮 1 条、180 秒是为了观察游标续采的验收参数。实际订阅应结合可接受的积压、交付配额和实测扫描耗时设定两项参数，调度间隔还受平台权限约束。

## 时间与覆盖合同

| 字段 | 含义 |
| --- | --- |
| `first_observed_at` | 本次交付所依据的订阅快照中，该规范网址最早被保存的搜索页观察时间。续采保留这个时间。 |
| `publication_time_status=unknown` | 本模式不主动请求发布方核时；不宣称已核实发布时间。 |
| `published_at=null` | SearchFlow 规范化读回和 JSONL 中的真实发布时间未知；CSV 对应空单元格。 |
| `middle_published_at` | 中台当前文档的原生时间，仅供审计；不是固定版本发布证据，可能是接收时间补值。 |
| checkpoint `high_watermark` | 已处理调度轮次的截止，不是文章发布时间或全网覆盖水位。 |
| `snapshot_complete` | 该关键词配置的 1–11 页均确认，且观察项有可用目标地址及要求字段。不代表全网无遗漏。 |

未知发布时间时不发送 `content.published_at`。Marsyoo 现有接口会用 `source.received_at` 补值，其原生显示和时间筛选仍采用该字段。以固定版本 `platform_payload.schema_version=searchflow-web-link-discovery-1` 为准，包含独立发现时间、发布时间未知状态、规范 URL、标题摘要、订阅范围、任务身份。发现文档使用独立的 `searchflow-web-link:` 外部身份，与原发布文档分别保存，防止后续发现更新覆盖已核实的发布时间。读回兼容此前已经写入的试验版本。

## 去重与时间优化

1. 搜索保持 11 页，沿用规范 URL 处理，清除跟踪参数变体，保留真实来源。发现模式的目标补解析最多两轮，每轮只请求仍未确认的跳转，沿用既有准入，最多 3 并发和 60 秒，服从采集截止。首次补解析仍有未确认目标时，至少等 180 秒才做第二轮。断点保存两轮尝试、恢复地址和续跑时间，等待期间无需重复搜索。
2. 通过 `sf_web_discovery_deliveries` 持久记录最终 accepted/duplicate 回执；同订阅范围不重复交付，相同任务重领可复用原回执。不同订阅独立，不冒充全系统全局新增量。
3. 超出 `max_items` 的链接持久保存为待交付项。下一轮先消费原快照，保留原观察时间，不重新搜索 11 页、不重新探测发布方时间。
4. 续采结果明确 `reused_snapshot=true` 与 `snapshot_task_id`；不能将续采包装成新搜索。清完快照后的下一轮才重搜。积压期间不保证观察到每个调度间隔的临时结果。
5. 缺页、目标仍未确认或要求字段缺失时保留已确认交付，任务失败且不提交新 checkpoint。已经交付的链接仍登记，避免下次重复上传。

## 固定版本读回与导出

`WhaleReadbackClient.read_link_discovery(target, expected_payload=...)` 必须提供来源侧保存的期望载荷，核对指定文档、数据集、平台、版本和载荷 SHA256；绝不从当前文档时间重建发布时间。中台原生补时间仅在 `middle_published_at` 中返回。

`scripts/export_web_link_discovery.py` 接受 1–100 条 manifest，结构为 `[ {"target": {...}, "expected_payload": {...}} ]`。`target` 包含四项身份及 `expected_platform_payload_hash`（不带前缀 SHA256）。先验证全部条目，后写 CSV/JSONL，目标文件已存在则拒绝覆盖；CSV 防止标题触发公式执行。仓库根目录运行：

```sh
python -m scripts.export_web_link_discovery manifest.json \
  --base-url https://YOUR-MIDDLE-HOST \
  --consumer-key-file /PRIVATE/consumer-key \
  --output-prefix /OUTPUT/verified-links
```

这是正式采集端和独立导出适配，不是对 Marsyoo 页面或现有网站全部历史导出的改造。没有获证的旧版本不能凭当前日期自动转换成“已核实发布时间”。

## 发布、验收与回滚

本地验收覆盖显式启用、订阅范围、未知时间、中台补时、固定版本篡改拒绝、跨轮重开去重、原快照续采、零新增、缺页或目标未确认时冻结水位，以及原发布窗口模式回归。2026 年 12 月 4 日新加坡时间 15:21，正式 `OpenAI` 订阅完成连续两轮交付。首轮 11 页 91 条观测均确认目标网址，用时 36 分 43 秒，含约 30 分钟验证码冷却。第二轮使用原快照交付，用时 14.7 秒，零新搜索。两条入库回执、固定版本哈希和独立 CSV/JSONL 导出已复核，测试订阅已暂停。

发布只在当前冻结代码上加入此模式，保留其他生产差异。正式运行器的 Docker `unless-stopped` 持久保存新冻结挂载与单一功能开关；临时验证实例沿用原 `restart=no`，不改为自启动。已检查现行 systemd 和工作台 Compose 的启动项，没有显式启动这两个独立运行器的历史 Compose 入口。后续手工重建须复用新发布目录，不能运行历史归档启动文件。未执行整机重启演练，配置核验不能冒充重启实测。

回滚先暂停新增发现订阅并排空在途，保留任务日志、游标和去重小表，再恢复本轮保留的原容器及原 restart 策略。原包不支持发现模式，不能让它继续领取未暂停的新模式订阅。无需回滚或修改中台数据，不删除已有业务记录。
