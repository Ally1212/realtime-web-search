# OpenSERP 会话缓存修复

基于上游提交 `29c7b0fbe09640160efcfc1f1e04e60e0fbe60e9`、Go 1.24.6。

`openserp-lane-ownership.patch` 在归一化会话键时复制字符串，防止长生命周期 map 引用请求缓冲；LRU 删除未取得进展时清空会话缓存并返回，避免无限持锁。`openserp-lane-ownership-test.patch` 验证借用缓冲变化后已保存键仍不变及缓存容量限制。

服务器构建目录：`/home/azureuser/openserp-capacity-build/karust-openserp-29c7b0f`。构建：`go test ./core -run Lane -count=1 -timeout=90s`，然后 `CGO_ENABLED=0 go build -trimpath -o openserp-lane-fixed .`。运行镜像继承原生产镜像，只替换二进制，名称 `realtime-openserp:0.8.12-lane-fixed-20261007`。

这两处修复针对已定位的淘汰循环与借用字符串风险，尚不能证明历史故障确由请求缓冲复用触发，也不代表已经解决 Google 限流或产能达标。

回滚：恢复服务器 `compose.yaml.before-lane-fixed-20261007` 与 `openserp/config.yaml.before-lane-fixed-20261007`，重建 OpenSERP 容器。

`openserp-google-diagnostics.patch` 增加仅在结果解析失败时启用的本地 HTML 快照，通过 `OPENSERP_DIAGNOSTIC_DIR` 开关控制；不包含代理/请求头。

`openserp-google-ready-results.patch` 要求 Google 的宽泛结果容器包含 `h3`，排除只有分享按钮的初始搜索壳。真实失败 DOM 的旧容器匹配数为 1、结果标题数为 0，导致立即进入结果解析并失败；新选择器让已有的等待逻辑继续等待结果标题。配套 fixture 测试验证搜索壳不被当作结果，以及新布局文章结果仍可识别。是否提升搜索成功率仍需固定配置实测。

`openserp-google-observed-url.patch` 在响应中提供搜索完成时观测到的 URL。先应用这个补丁，再应用 `openserp-google-realtime.patch`。指定 `google_realtime=true` 的 Google Web 请求使用浏览器渲染后的 DOM 批量解析，保留 PAA 节点，检测到验证码即终止。实时路径使用独立缓存键。是否达到真实时延要求仍需端到端实测。

## Maps 关键词监测覆盖证据

`gosom-maps-keyword-coverage.patch` 基于 gosom v1.18.2 提交 `146aefe83844960bb534f335261a4435783a58cc`。只有评论采集模式使用此候选二进制。仍使用上游浏览器搜索、地点详情和评论读取。补丁从正常的 HTTP 200 搜索响应确认明确的列表末尾或单地点跳转，并输出采集器内部标记。Python 要求标记只能出现一次，同一个搜索种子必须输出全部地点记录。评论数量、ID 和发布时间仍逐地点校验。列表覆盖指本次 Google Maps 返回的列表。

在固定上游源树应用补丁后构建和测试：

```sh
git apply /path/to/gosom-maps-keyword-coverage.patch
GOTOOLCHAIN=go1.27.3 go test ./gmaps ./runner/... -count=1
GOTOOLCHAIN=go1.27.3 CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w' -o scraper .
```

构建产物 SHA256 为 `5451b453d465ebaf80dda85ab6a5f59a7ccc369b7448c1e552e1f295817fc24d`。候选环境使用 `review_binary` 指向该产物，实时 Maps 继续使用既有二进制。输出种子字段为上游 JSON 的 `input_id`，不是 `id`；每个输出还须具有不同的非空 `data_id`，避免重复地点代替缺失地点。

评论浏览器配置另设 `review_browser_cache`。运行器在本次可写临时目录建立缓存视图，复用只读的驱动和浏览器目录，但不复用上次 `.links`。驱动必须能由运行 UID 执行；不要通过修改共用缓存权限或以 root 运行来掩盖权限问题。当前验证部署为 UID 1000 复制驱动目录，并单独只读挂载预装浏览器到 `/qa-cache/ms-playwright`，不复制整套浏览器。

`gosom-maps-explicit-zero-reviews.patch` 同样基于 v1.18.2，和覆盖补丁一起用于 r15 评论二进制。只有地点详情中的评论数字段明确为数值零时才输出 `review_count_explicit_zero: true`。字段缺失、格式不匹配和既有二进制的默认零仍不能当作空窗口证据。Python 同时要求地点范围已确认，而且没有任何评论记录，才能接受空窗口。评论入口允许新旧两个冻结产物的哈希，实时入口继续校验原实时二进制。

`deploy/searchflow-keyword-monitor.compose.yaml` 中的 `google-maps-keyword-validation` 仅在 `maps-validation` profile 下启用，固定 `validation_raw`、`--once` 和不重启。上线前配置 `MARSYOO_KEYWORD_MAPS_CODE`、`MARSYOO_KEYWORD_MAPS_BIN`、`MARSYOO_KEYWORD_MAPS_CACHE`、`MARSYOO_KEYWORD_MAPS_BROWSERS`、`MARSYOO_KEYWORD_MAPS_CONFIG` 对应冻结版本及只读缓存路径，并将专属验证 Key 放在 `private/maps/collector-key`（0600）。此入口不是正式周期验收通过的声明；正式开放仍须完成两轮、入库回执与指定版本读回。
