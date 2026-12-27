# `/flow` 交付契约与本地配置参考

按需读取：仅在初始化本地配置、核对 `lark-cli` 参数或对接项目适配器时查阅。

## 1. 本地配置文件 Schema

默认路径：`${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（未设置且不存在时回退读取 `~/.config/agent-req/feishu.json`，建议权限 `chmod 600`）。**仅存静态坐标与本地适配器映射，严禁写入需求运行态。**

```json
{
  "schema_version": 1,
  "space_id": "<wiki_space_id>",
  "active_folder_node_token": "<active_folder_node_token>",
  "active_folder_url": "https://<your-tenant>.feishu.cn/wiki/<active_folder_node_token>",
  "base_node_token": "<base_wiki_node_token>",
  "base_url": "https://<your-tenant>.feishu.cn/wiki/<base_wiki_node_token>",
  "base_token": "<base_obj_token>",
  "table_id": "<table_id>",
  "table_name": "需求台账",
  "archive_month_format": "%Y%m",
  "views": {
    "kanban": "<view_id>",
    "branches": "<view_id>",
    "monthly": "<view_id>"
  },
  "adapters": {
    "test_dir_root": "/tmp/flow-test",
    "deploy_test_cmd": "<optional path to 3-action deploy-test CLI>",
    "preflight_cmd": "<optional 0-token test-env preflight command>",
    "context_pack_cmd": "<optional test context-pack command>",
    "matrix_report_cmd": "<optional matrix-report command>",
    "release_doc_skill": "<optional release-doc skill name>",
    "qa_cases_skill": "$gen-test-case",
    "l1_skill": "<optional L1 integration-test skill name>",
    "l2_skill": "<optional L2 env-verify skill name>",
    "release_watch_skill": "<optional prod release-watch skill name>"
  }
}
```

## 2. 飞书台账 10 列模型（8 核心列 + 2 业务日期）

| 列名 | 类型 | 语义与写入约束 |
|---|---|---|
| `deliverable_id` | Text（主列） | 独立发版交付单元唯一键（幂等检索键） |
| `req_id` | Text | 需求/单据编号（多阶段分卷可共享同一 `req_id`） |
| `title` | Text | 交付单元短标题 |
| `status` | SingleSelect | `DESIGN` \| `READY` \| `DELIVERING` \| `TESTING` \| `RELEASED` \| `CLOSED` \| `CANCELLED`（写入传单元素数组如 `["READY"]`） |
| `workspace_url` | URL / Text | `活跃需求/<deliverable_id> <title>` Wiki 节点纯文本 URL（`https://...`，**严禁**写入 Markdown `[url](url)` 链接） |
| `impl_ref` | Text | 已确认封板的实施方案链接与修订号（如 `<url> @rev:<revision_id>`） |
| `targets` | Text | 目标仓库/分支/已验 SHA（如 `repo-a@feat/xxx (abc1234)`） |
| `blocker` | Text | 命中 4 类停机条件时写入 `[类型] 原因｜下一步`；恢复推进时传 `null` 清空 |
| `提测日期` | DateTime | **仅在** `test` 环境 `verify-rollout` + 必跑验证 PASS 后写入（`YYYY-MM-DD 00:00`） |
| `上线日期` | DateTime | **仅在** 用户确认生产已上线后写入（`YYYY-MM-DD 00:00`） |

## 3. `lark-cli` 最小操作约定

全部读写统一加 `--as user`，并校验 JSON 输出 `ok == true`（若命令返回异步或并发错误 `1254291`，先串行重试，不并发写同一张表）：

```bash
# 1) 按 deliverable_id 查台账（务必加 --json 输出到 stdout；切勿省略，否则默认 ndjson 会在当前目录落盘文件污染 Git 工作区）
lark-cli base +record-list \
  --base-token "$BASE_TOKEN" --table-id "$TABLE_ID" \
  --filter-json '{"logic":"and","conditions":[["deliverable_id","==","<deliverable_id>"]]}' \
  --json --as user

# 2) 新增 / 更新台账行（SingleSelect 用 ["VALUE"]，清空单元格用 null；workspace_url 必须写纯文本 https://... URL，严禁 Markdown [url](url)）
lark-cli base +record-batch-create \
  --base-token "$BASE_TOKEN" --table-id "$TABLE_ID" \
  --json '{"create_records":[{"deliverable_id":"<id>","req_id":"<req_id>","title":"<title>","status":["DESIGN"],"workspace_url":"https://<your-tenant>.feishu.cn/wiki/<node_token>"}]}' \
  --as user

lark-cli base +record-batch-update \
  --base-token "$BASE_TOKEN" --table-id "$TABLE_ID" \
  --json '{"update_records":{"<record_id>":{"status":["DELIVERING"],"blocker":null}}}' \
  --as user

# 3) 列出 / 创建 / 移动 Wiki 节点
lark-cli wiki +node-list --space-id "$SPACE_ID" --parent-node-token "$ACTIVE_FOLDER_TOKEN" --as user
lark-cli wiki +node-create --parent-node-token "$ACTIVE_FOLDER_TOKEN" --title "<deliverable_id> <title>" --as user
lark-cli wiki +move --node-token "<deliverable_node_token>" --target-parent-token "<yyyymm_node_token>" --as user

# 4) 读取实施方案最新内容与 revision_id（默认 --revision-id -1）
lark-cli docs +fetch --doc "<impl_url>" --doc-format markdown --as user
```

## 4. 轻量化下游交接契约与 `deploy_test` 插槽

下游技能无需感知 `/flow` 存在；`/flow` 仅在调用边界按以下概念契约收发上下文：

- **Inputs**：`deliverable_id`、`sources`（PRD / `impl_ref`）、`targets`（repo/branch/SHA）、`constraints`（不可越界约束）、`artifacts`（如 `<test_dir_root>/<deliverable_id>/{context-pack.md,matrix.md}`）。
- **Outputs**：结论枚举 `PASS | FAIL | BLOCKED | SKIPPED`、已验证 `SHA/image`、证据链接/报告路径、未闭项清单。

**可插拔 3 动作 `deploy_test` 槽位**（未来 GitLab CI API 或其他 CI 工具直接替换同一 CLI 接口）：

| 子命令 | 契约要求 |
|---|---|
| `submit` | 白名单校验目标服务/任务；硬锁定目标分支为 `test`；校验特性提交已是 `test` 祖先；硬拒绝任何 `prod` 请求 |
| `status` | 查询并返回当前部署/流水线状态（仅作过程观测，不作为发布完成凭证） |
| `verify-rollout` | 实时查询测试环境运行镜像/SHA 并与 `targets` 比对，未匹配则不得进入 L2 PASS 或 `TESTING` |

> **可选事件通知**：若本机已安装 `dev-flywheel`，`/flow deliver` 在达成提测里程碑（`TESTING`）、命中决策熔断或执行阻塞（`BLOCKED`）时，可调用 `dev-flywheel notify-event --title "<标题>" --status <ok|warn|error> --deliverable "<deliverable_id>" --body "<摘要>"` 发送本人私聊提醒。
