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
    "review_loop_skill": "<optional final dual-review skill, e.g. review-loop>",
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
| `workspace_url` | URL / Text | `活跃需求/<deliverable_id> <title>` Wiki 节点纯文本 URL（`https://...`，**严禁**写入 Markdown `[url](url)` 链接；注意飞书回读文本列时可能自动转为 `[https://...](https://...)`，解析时须剥离 Markdown 链接外壳） |
| `impl_ref` | Text | 已确认封板的实施方案链接与修订号（如 `<url> @rev:<revision_id>`） |
| `targets` | Text | 目标仓库/分支与双 SHA（零新增列）：`repo-a@feat/xxx (feature=<feature_sha>, deploy=<deploy_sha>)` |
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
# 注意：wiki +move 不支持 --space-id，切勿传入 --space-id，仅传 --node-token 与 --target-parent-token
lark-cli wiki +move --node-token "<deliverable_node_token>" --target-parent-token "<yyyymm_node_token>" --as user --format json

# 4) 读取实施方案最新内容与 revision_id（默认 --revision-id -1）
lark-cli docs +fetch --doc "<impl_url>" --doc-format markdown --as user
```

> **回读解析防坑（`workspace_url` / `impl_ref`）**：飞书多维表格在回读文本列时会自动将纯 URL 渲染为 Markdown 链接 `[https://...](https://...)`。解析从 Base 读回的 `workspace_url` 或 `impl_ref` 时，须先剥离 Markdown `[text](url)` 包装提取真实裸 URL，再传给 `lark-cli` 或下游技能。

## 4. 轻量化下游交接契约与 `deploy_test` 插槽

下游技能无需感知 `/flow` 存在；`/flow` 仅在调用边界按以下概念契约收发上下文：

- **Inputs**：`deliverable_id`、`sources`（PRD / `impl_ref`）、`targets`（repo/branch/SHA）、`constraints`（不可越界约束）、`artifacts`（如 `<test_dir_root>/<deliverable_id>/{context-pack.md,matrix.md}`）。
- **Outputs**：结论枚举 `PASS | FAIL | FUSE | BLOCKED | SKIPPED`、已验证 `SHA/image`（审查类附 `code_changed`）、证据链接/报告路径、未闭项清单。

**可插拔 3 动作 `deploy_test` 槽位**（未来 GitLab CI API 或其他 CI 工具直接替换同一 CLI 接口）：

| 子命令 | 契约要求 |
|---|---|
| `submit` | 白名单校验目标服务/任务；硬锁定目标分支为 `test`；负责合入 `test` 或校验 `feature_sha` 已是 `deploy_sha`（`test` 提交）祖先；硬拒绝任何 `prod` 请求 |
| `status` | 查询并返回当前部署/流水线状态（仅作过程观测，不作为发布完成凭证） |
| `verify-rollout` | 校验 `feature_sha` 为 `deploy_sha` 祖先 **且** 实时查询测试环境运行镜像 == `deploy_sha`（未配 CI 适配器时也允许人工合入/部署后借此证据闭环，避免死锁） |

> **可选 L1 未映射用例缺口补齐**：在 `$gen-test-case` 生成 `matrix.md` 并完成首轮 L1 集成测试后、调用 `matrix_report_cmd` 门禁前，若 `matrix.md` 仍存在未映射到测试方法或证据的 L1 范围 `TC-*` 行，可追加一次定向补齐（补充/绑定对应 L1 自动化测试，或显式注明 `BLOCKED`/`SKIPPED` 客观原因），避免因漏映射导致 `UNKNOWN > 0`；**若补齐修改或新增了测试代码，必须重跑构测并 commit/push，同时刷新 `feature_sha` 后再执行 `deploy_test` / `verify-rollout`**。

> **可选事件通知**：若本机已安装 `dev-flywheel`，`/flow deliver` 在达成提测里程碑（`TESTING`）、命中决策熔断或执行阻塞（`BLOCKED`）时，可调用 `dev-flywheel notify-event --title "<标题>" --status <ok|warn|error> --deliverable "<deliverable_id>" --body "<摘要>"` 发送本人私聊提醒。

## 5. 串行多 AGY 自适应接力（Serial Multi-AGY Relay）调用参考

`/flow deliver` 外层串行拉起全新 `run_agy.sh --mode accept-edits` 窗口，自适应拆批与安全边界换窗由 `orchestrator` 决策，按 `(deliverable_id, repo)` 显式解析的 `<orch_dir>/STATE.md`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`）为唯一交接契约：

```bash
# 编码接力窗口（编辑代码，保留 Java Hook）
~/.agents/skills/agy/scripts/run_agy.sh \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/relay-prompt.md"

# 收尾交付窗口（非直接编改 Java 时传 --skip-java-hook 防 Stop Hook 误触发）
~/.agents/skills/agy/scripts/run_agy.sh \
  --mode accept-edits --skip-java-hook \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/tail-prompt.md"
```

- **输入与恢复前置**：显式传入 `<orch_dir>`、本次 `relay_id`、冻结 `impl.md`（`baseline.md`/`pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需检索，不整卷复制到 `<orch_dir>`）、`STATE.md`、角色（编码接力或收尾交付）及人类新拍板；启动前核验 repo、branch、`impl_ref` 版本与 Git 祖先关系。若 `STATE.md` 已是 `DONE` 且匹配当前 `HEAD`、`impl_ref` 与空 worktree 则短路编码；从 `FUSE`/`BLOCKED` 恢复前先将人工拍板写入 `common.md` 并清空 `STATE.md` 过期 `阻塞/待拍板`。
- **严格有序退出路由**（每次 `run_agy.sh` 返回后按 ①→④ 判定）：
  1. 先查 wrapper `exit` / `failure_kind`，并跑 `worktree.sh list` 确认无残留存活写入者；
  2. `failure_kind=network|timeout` 在核对 worktree/Git 干净后最多新窗重试 **2 次**；`quota` 或其他非瞬态 `exit != 0` 立即 `BLOCKED` 停机（**严禁**落入过期 `CONTINUE`；本次新鲜写入的 `FUSE`/`BLOCKED` 仍正常停机）；
  3. 仅当 `STATE.md` 存在、`checkpoint: FINAL` 匹配当前 `relay_id` 且有进展（`HEAD` 或批次表推进；连续 ≥2 次零进展 `CONTINUE` → `BLOCKED`）时，才接受 `CONTINUE`（拉新窗）或 `DONE`（进入收尾交付）；
  4. 收尾交付与编码 `DONE` 解耦：外层收尾窗口保持 `--skip-java-hook`（仅在 `review-loop` Fixer 改 Java 时用 `--hook-files` 局部启用 Hook，或在改码后显式跑门禁）。`adapters.review_loop_skill` 由主控按风险自适应调用（仅改动大/跨模块耦合高、存在未批审增量或用户显式要求时运行，且若运行则派发 `orchestrator` 时跳过 Step 5；常规已逐批独立 `/gpt` 验收全绿的变更直接跳过；若返回 `code_changed=true` 须重跑构测/门禁 + commit/push 刷新 `feature_sha`，返回 `FUSE`/`BLOCKED` 写 `blocker` 停机）。**未过 `matrix-report --require-pass` 严禁写 `TESTING`**；任何重跑 L2 须同步刷新 `targets` + `blocker`（禁半写）；`release-doc` 实证 `[上线阻塞]` 失败项须保留在 Base `blocker` 中直至上线前解除，不随 `TESTING` 清空。Wiki 子节点先查后建、复用匹配 SHA 证据，已满足的 `TESTING` 直接短路并保留原 `提测日期`。派发上线文档、测试用例生成、L1/L2 验证等需联网只读核查、读本地凭据、写飞书或落盘临时产物的 Codex 任务时，必须传 `--sandbox danger-full-access --skip-java-hook`（仅编写 Java 测试时保留 Hook，纯静态代码审查才用 `--sandbox read-only`）。
