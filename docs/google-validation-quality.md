# Google Search 千条质量门禁

本工具是 AIAPP-124 的本地验收候选，不启动采集、不上传、不改任务或钱包。它只能检查提交的证据；测试夹具通过不表示已有 1,000 条真实新采记录，也不表示生产验收通过。

## 输入与范围

使用操作者获准导出的私有 JSON manifest，字段必须为：

```json
{
  "schema_version": "google-search-quality-1",
  "environment": "validation_raw",
  "dataset_id": "获准的 staging 数据集 ID",
  "source_platform": "google_search",
  "window_start": "2026-11-28T10:00:00Z",
  "window_end": "2026-11-28T11:00:00Z",
  "records": []
}
```

`records[]` 每项包含且只包含：

- `message`：实际保存并上传的 `link_message(search_snapshot=True)` + `bind_live_observation` 消息，不手工重建。消息的数据集、来源、原始 payload/hash 和正文保留原值。
- `receipt`：实际终态回执，至少含 `status: accepted|duplicate`、`document_id`、`version_id`。受理中的 queued 不合格。
- `cache_hit`：来自真实来源记录的布尔值。只有严格 `false` 能计入新采样本；未知不可补为 false。

时间窗口为闭合历史区间 `[window_start, window_end)`。记录时间使用原消息的 `source.received_at`，不冒充出版时间。未知 `published_at` 可以省略并单列统计；非法、无时区或晚于采集完成的发布时间不能通过。样本选取及来源日志应另存审计依据，不能从结果中删除失败或缺字段行来改善比例。

`environment` 是操作者提供的声明，不是中台环境证明。工具核对消息、Consumer 读回与 manifest 的数据集一致，但不能仅凭同名字符串证明数据集实际属于 staging。使用前须独立核验正式 staging 许可和数据集登记；不得把生产数据集重标成 `validation_raw`。manifest 含原始数据，须按原许可保留并设置私有权限，不提交 Git。

## 执行

已于 2026-11-29 登录读取正式 OpenAPI：`POST /v1/versions/batch-get` 的正文位于 **每个固定版本响应项** 的 `/body`，不在 `/version/body_text`。必须显式传入 `--version-body-pointer /body`。路径不能指向 `platform_payload`、当前 document 或 metadata。`search_snapshot_text` 的存在不能证明标准正文实际写入。独立正文端点为 `GET /v1/documents/{document_id}/content?version_id={固定版本}`，不得省略版本号后用 current 替代。

正式历史样本的批量版本请求显式 `include_body=true` 后仍未返回 `/body`，同一版本的 `/content` 返回 403；现有 Consumer 尚不能完成实际标准正文读回。网页文档登录凭据不替代 Consumer 的字段授权，不能把本工具的合成测试或版本元信息算作千条真实验收。

仅本地检查，不访问中台：

```bash
.venv/bin/python -m scripts.google_validation_quality /私有目录/sample.json \
  --version-body-pointer /body
```

此模式固定版本证据未请求，必须返回 `quality_failed`、退出码 2；不能拿本地消息当已读回。

获准后进行只读 Consumer 校验：

```bash
.venv/bin/python -m scripts.google_validation_quality /私有目录/sample.json \
  --version-body-pointer /body --readback \
  --base-url https://获准的中台主机 \
  --consumer-key-file /私有目录/consumer-key
```

也可通过 `WHALE_CONSUMER_READ_KEY` 提供凭据；不要把 Key 放在命令参数或 manifest。只有明确 `--readback` 才创建客户端。每批最多 100 个固定版本、document 子批最多 50 个，版本读取显式 `include_body=true`；保留现有客户端退避。遇权限拒绝、传输/协议错误或长限流立即停止后续批次，剩余项标不可读，不自动轮换凭据、不补成成功。已有短 429 重试仍由原客户端执行。

## 判定

- 至少 1,000 个窗口内、明确非缓存、唯一的新采观察；同一记录复制 1,000 次不满足样本量。同 URL 在不同真实 request 中出现不是自动重复。重复口径为 `request_id/page/normalized_url`、`source_record_key`、`document_id/version_id` 任一复用；重复率严格 `<3%`。
- 按 `middle_query_id + collection_task_id` 汇总 Top20，保留两页各自的 request ID；每个入选查询必须含绝对自然排名 1–20，不允许缺首页或同排名对应不同记录。这是本工具的完整 Top20 取样前提，不把它声称为额外的 GEN-14 原文阈值；不影响普通深采 11 页配置。
- title/domain/snippet 三字段完整率 `≥98%`；完整记录的标准正文严格等于原始 `title + 换行 + URL hostname + 换行 + snippet`，不请求出版社全文。来源消息及实际固定版本正文必须一致。空正文率严格 `<1%`，未来时间 0。
- 核对终态回执、document/version/dataset/source 身份、固定版本 raw payload hash 及真实 platform payload hash。缺少实际版本正文、只有 metadata/快照正文、hash 不符或权限不足都不通过。格式错误的行保留在总分母，不静默过滤。空正文比例只对实际可读正文计算；无可读正文时 `rate=null`，不是 0%。

输出仅包含计数、分子/分母、描述性比例、失败门槛及 manifest SHA-256，不输出查询、URL、正文、文档 ID 或 Key。相关 SERP 行不视为独立随机样本，不编造置信区间。退出码 0 仅表示 `quality_pass`；报告始终保留 `production_acceptance=false` 及来源真实性仍需独立复核的说明。

## 当前证据

本工具的 oracle 测试使用明确标记的合成消息和 mock Consumer，不计入真实千条样本。正式版本正文契约已取得，但仍没有获准的完整真实 `validation_raw` 新采 manifest，也没有实际标准正文成功读回证据；GEN-14 和 AIAPP-124 整体均未通过。
