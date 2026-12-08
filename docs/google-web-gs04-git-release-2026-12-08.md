# Google Web 摘要与观察快照修复：Git 交付核验

日期：2026-12-08，新加坡时间。

## 范围

本轮按用户指令提交、推送 Google Web link_discovery 的已完成修复，并核对生产部署。提交包含摘要正文映射、固定内容与独立观察快照验证、缺页部分交付与积压续交付、Consumer 注入、导出及对应测试。仅暂存本功能；工作区中的 News 修改、设计稿、其他历史文档及全部 output 证据不随本次提交。

`middle_keyword_runtime.py` 同时存在未提交的 News 修改，本轮只将 Web 部分放入 Git 索引，保留原工作区文件，避免混入其他功能。测试使用从索引导出的完整代码树，而不是混有其他修改的当前工作区。

## 新鲜验证

1. 索引代码在独立临时 UTF-8 PostgreSQL 上执行 10 组相关测试：230 passed、126 subtests passed，无失败、无跳过、无排除。覆盖摘要变化、同内容不同观察、缺快照与错版本拒绝、权限、稳定消息重放、断点、积压去重、SQLite/PG 恢复、导出及相邻实时/Maps/截止时间行为。临时数据库退出时已停止。
2. 已暂存 Python 文件 AST 解析及 `git diff --cached --check` 通过；未将文档令牌提交。OCR delegate 解析本功能范围和 Python 规则，当前代理复查 15 份代码/测试及两份功能说明，无剩余已确认阻断问题；不代表全仓库审查。
3. 再次读取官方索引、ingest、collection-modes，均 HTTP 200、非登录 HTML，不跟随跳转；snapshot 仍为 `b9cf17b8c442948d6c5c0c995e0fcb01feb520dd6cb2a376a008cea728d584ec`。
4. 生产只读核验：9 份相关运行文件与此前通过真实验收的冻结候选逐字节一致；独立快照已启用，能力为 identity/title/body/metrics，扫描进度表存在。四个已有成功任务重新读取指定内容版本与对应观察快照，实际 CSV/JSONL 全字段比较通过。未创建任务、重放上传或发起 Google 搜索。

## 部署处理

修复已在 13:13:56 发布到 `searchflow-middle-live-1`。本轮检查时同一容器运行正常、异常重启数 0，修复文件未发生漂移。因此采用幂等部署核对和版本登记，不为重复发布相同文件而重启服务，不重跑只能执行一次的旧发布脚本。

生产使用既有冻结基线叠加本功能补丁，并非当前 main 的整仓部署。Git 基线还有其他已经提交的跨来源修改，不能为让全文件哈希等于 main 而一并上线。三个新增 Web helper 与提交版本字节一致；共享模块保留冻结基线，其本功能实现已存在且通过上述读回核验。部署记录必须分别保存 Git 提交及实际运行文件哈希，不把二者冒充整仓字节一致。

本轮证据目录为 `output/gs04-git-release-20261208/`：`staged-tests.log`、`staged-junit.xml`、`preflight.json`、`review-preview.json`、`review-rules.json`。首次只读核验脚本因嵌套字符串转义报语法错误，未执行业务操作，原失败日志保留；修正后完整核验通过。推送后另存 `deployment.json`，服务器以 Git 提交命名的独立发布目录保存版本与实际运行哈希关联。

回退沿用服务器 `/home/azureuser/searchflow-releases/gs04-observation-snapshots-20261208/backup-attempt-2/`，实际回退前仍须排空在途任务并保留当前 journal，不自动执行回退。

## 不扩大验收结论

本轮不是重新验收四大功能或所有来源，不宣称长期稳定性、SLA、浏览器下载或全部页覆盖通过。既有真实订阅两轮仍是 partial，缺页事实及旧失败任务不改写。全局自动采集、网页全文、旧上传与旧领取开关保持关闭；页数上限保持 11。
