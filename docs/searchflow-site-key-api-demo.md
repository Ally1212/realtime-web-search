# SearchFlow 登录 Key 接入演示

这个演示让网页登录和数据 API 共用一把 Key。网页登录时在表单里输入 Key。代码或 AI 调用数据时，把同一把 Key 放进 `Authorization: Bearer`。

```sh
curl -fsS "$SEARCHFLOW_DEMO_URL/v1/usage" \
  -H "Authorization: Bearer $SEARCHFLOW_LOGIN_KEY"
```

用同一把 Key 登录工作台，在「快速使用」创建任务，然后用上面的请求头访问 `GET /v1/jobs/{id}/status`。任务就绪后，跟随响应中的 `data_url` 或 `export_url` 读取和下载。持有相同登录 Key 的人共享网站任务、结果和额度。原客户空间仍使用各自的客户 API 密钥。

## 启用演示

在访问服务的私有配置里设置演示登录 Key 和网站共享空间的服务凭据，再使用更新后的访问服务和应用 Nginx 配置。登录 Key 的校验和有效期沿用访问服务的配置。登录后，「API 工具」会把演示 Key 填入可复制命令。

演示站已启用数据查询、采集和下载。密钥管理仍由原客户凭据处理。公开 Markdown 和 OpenAPI 保留凭据占位符。
