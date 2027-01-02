# `/flow` 交付契约与本地配置参考

按需读取：仅在初始化本地配置、核对仓能力 Schema、`lark-cli` 参数或对接项目适配器时查阅。

## 1. 本地配置与 3 级仓能力解析

默认配置路径：`${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（未设置且不存在时回退读取 `~/.config/agent-req/feishu.json`，建议权限 `chmod 600`）。**仅存静态坐标与适配器映射，严禁写入需求运行态。**

### 1.1 `feishu.json` Schema（含可选 `repo_profiles`）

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
  "metrics_table_id": "<optional_metrics_table_id_auto_filled_by_flow_metrics_ensure_table>",
  "metrics_table_name": "交付度量",
  "archive_month_format": "%Y%m",
  "views": {
    "kanban": "<view_id>",
    "branches": "<view_id>",
    "monthly": "<view_id>"
  },
  "adapters": {
    "test_dir_root": "~/.local/state/agent-flow/test",
    "review_loop_skill": "<optional final dual-review skill, e.g. review-loop>",
    "deploy_test_cmd": "<optional path to 4-action deploy-test CLI>",
    "preflight_cmd": "<optional 0-token test-env preflight command>",
    "context_pack_cmd": "<optional test context-pack command>",
    "matrix_report_cmd": "<optional matrix-report command>",
    "release_doc_skill": "<optional release-doc skill name>",
    "qa_cases_skill": "$gen-test-case",
    "l1_skill": "<optional L1/local integration-test skill name>",
    "l2_skill": "<optional L2/live env-verify skill name>",
    "release_watch_skill": "<optional prod release-watch skill name>"
  },
  "repo_profiles": {
    "<repo_name>": {
      "stack": "go-game-server",
      "profile_doc": "game-server.md",
      "worktree_strategy": "ephemeral",
      "build_check": "go test -race ./...",
      "adapters": {
        "deploy_test_cmd": "none"
      }
    }
  }
}
```

### 1.2 `<repo>/.agent-flow.json` Schema 与 3 级优先级

仓能力由无状态脚本 `flow_profile.py resolve` 按 3 级只读解析（高优先级覆盖低优先级，`adapters` 浅合并）：
1. **`<repo>/.agent-flow.json`**（最高，随仓版本化）
2. **`feishu.json` 的 `repo_profiles[<repo_name>]`**（本机覆盖，默认 `repo_name` 为仓目录名）
3. **`feishu.json` 顶层 `adapters`**（全局默认；前两层均不存在时 **100% 兼容既有 Java 仓行为**）

```json
{
  "stack": "default | java-microservice | go-game-server | cpp-game-server | web | client",
  "profile_doc": "<name>.md",
  "worktree_strategy": "ephemeral | shared-build-cache | serial",
  "build_check": "<optional repo-level build/test/lint command>",
  "test_paths": ["src/test/**", "**/*_test.go", "**/*.spec.ts"],
  "human_gates": ["device_qa"],
  "delivery_exit": "TESTING | VERIFIED",
  "adapters": {
    "release_doc_skill": "none",
    "deploy_test_cmd": "none",
    "l2_skill": "human_gate"
  }
}
```

- **`"none"` / `null` 显式禁能与跨栈防串味**：
  - 高优先级层中将某适配器设为 `"none"`（大小写不敏感）或 `null` 时，解析结果为 `null` 并记入 `disabled_capabilities`，对应阶段自动标记 `SKIPPED`。
  - **跨栈隔离**：当 `stack` 为 `default` / `java-microservice`（含零配置且仓内存在 `pom.xml` / `build.gradle*` 自动识别的既有 Java 仓，自动补 `profile_doc="java-microservice.md"` 与 `test_paths=["src/test/**"]`）时，完整继承全局 `adapters`；当 `stack` 显式为非 Java 栈（如 `go-game-server`、`cpp-game-server`、`web`、`client`）时，默认**仅继承跨栈通用键**（`test_dir_root`、`review_loop_skill`、`qa_cases_skill`），自动阻断 Java 专属命令泄漏（确需全继承时显式设 `"inherit_global_adapters": true`）。
- **`"human_gate"`（或 `{"mode": "human_gate", ...}`）**：一等人工签收门禁（归入 `human_gate_capabilities`，如真机/手感/外部控制台签收），命中后输出绑定精确产物锚点的核验清单并按 `BLOCKED` 停机，**绝不消耗代码修复配额**；重新产包后旧签收自动失效。
- **`delivery_exit`**：默认 `"TESTING"`（需通过阶段 C 部署/终验并写 `提测日期`）；无远程测试环境目标（纯 SDK/本地库/CLI 或产包签收型客户端）可设为 `"VERIFIED"`，通过必跑门禁后以 `--status TESTING` + `--deploy-sha <pkg:<hash>|na>` 零扩表收口且**不传 `--set-test-date`**（绝不虚构 `提测日期`）。
- **按需栈手册（禁止全量常驻主上下文）**：`profile_doc` 为 `references/profiles/` 下的相对路径（`flow_profile.py` 强校验文件存在且拒绝未知顶层键与不存在的 `--repo` 目录）：
  - [`profiles/java-microservice.md`](profiles/java-microservice.md) — Java 微服务（L0/L1 容器、`glab-mr`、`wait-rollout`、测试环境前置配置与 L2 终审细则）
  - [`profiles/game-server.md`](profiles/game-server.md) — Go / C++ 游戏服务端（`-race`/并发协议测试、ASan/UBSan、`shared-build-cache`/`serial` worktree）
  - [`profiles/client-and-fullstack.md`](profiles/client-and-fullstack.md) — Web/H5、游戏/端侧客户端与跨仓全栈（Preview/构建包、`human_gate`、两级交付与最早失效证据回流）

## 2. 飞书台账 10 列模型（8 核心列 + 2 业务日期，零新增列）

| 列名 | 类型 | 语义与写入约束 |
|---|---|---|
| `deliverable_id` | Text（主列） | 独立发版交付单元唯一键（幂等检索键） |
| `req_id` | Text | 需求/单据编号（多阶段分卷可共享同一 `req_id`） |
| `title` | Text | 交付单元短标题 |
| `status` | SingleSelect | `DESIGN` \| `READY` \| `DELIVERING` \| `TESTING` \| `CLOSED` \| `CANCELLED`（写入传单元素数组如 `["READY"]`；历史遗留 `RELEASED` 视作已上线事实，禁自动降级） |
| `workspace_url` | URL / Text | `活跃需求/<deliverable_id> <title>` Wiki 节点纯文本 URL（`https://...`，**严禁**写入 Markdown `[url](url)` 链接；回读文本列可能被飞书自动加外壳，解析须剥离） |
| `impl_ref` | Text | 已确认封板的实施方案链接与修订号（如 `<url> @rev:<revision_id>`；多卷 SSOT 逐份列出核对） |
| `targets` | Text | 目标仓库/分支与三锚点（零新增列，多仓按行分隔并由 `flow_feishu.py patch --repo` 局部合并）：`repo-a@feat/xxx (feature=<feature_sha>, verified=<verified_code_sha>, deploy=<anchor>)`，其中 `deploy` 锚点支持提交 SHA、`preview:<hash>`、`pkg:<hash>` 或 `na` |
| `blocker` | Text | 区分**执行阻塞**（含 `human_gate`，解除后移除）与**`[上线阻塞]`**（取得解除证据后移除）；多仓传 `--repo <repo>` 自动加 `[<repo>]` 作用域防互踩；无未闭项传 `null` |
| `提测日期` | DateTime | **仅在** `delivery_exit=TESTING` 且目标部署核验 + 必跑终验 PASS 后写入（`YYYY-MM-DD 00:00`）；无远程部署目标（`VERIFIED`）不虚构 |
| `上线日期` | DateTime | **仅在** 用户确认生产已上线后写入（`YYYY-MM-DD 00:00`） |

## 3. 无状态辅助脚本（`flow_feishu.py` / `flow_profile.py` / `check_relay.py`）

Base/Wiki 常规读写统一走 `~/.agents/skills/flow/scripts/flow_feishu.py`，仓能力解析走 `flow_profile.py`，度量走 `flow_metrics.py`（均零流程判断）：

```bash
FLOW_PROFILE=~/.agents/skills/flow/scripts/flow_profile.py
python3 "$FLOW_PROFILE" resolve --repo <repo_path> [--repo-name <name>] [--config <path>] [--json]

FLOW_FEISHU=~/.agents/skills/flow/scripts/flow_feishu.py
python3 "$FLOW_FEISHU" status [--check-rev] [--json]
python3 "$FLOW_FEISHU" get <deliverable_id>
python3 "$FLOW_FEISHU" init <deliverable_id> --req-id <req_id> --title "<title>" [--prd-url "<PRD_URL>"] [--meeting-url "<URL>"] [--source-text "<要点>"]
python3 "$FLOW_FEISHU" sync-decisions <deliverable_id> --doc "<PRD_URL>" --file <decisions.md> [--fallback-doc "<workspace_url>"]
python3 "$FLOW_FEISHU" patch <deliverable_id> --status DELIVERING --repo <repo> --branch <branch> --feature-sha <sha> --verified-sha "" --deploy-sha "" --clear-exec-blocker
python3 "$FLOW_FEISHU" patch <deliverable_id> --repo <repo> --verified-sha <sha>
python3 "$FLOW_FEISHU" patch <deliverable_id> --repo <repo> --deploy-sha <anchor>
python3 "$FLOW_FEISHU" find-child <workspace_url> "<title>" [--ensure]
python3 "$FLOW_FEISHU" archive <deliverable_id> [--month YYYYMM]

# 交付质量度量表（同 Base 第 2 张表 `交付度量`，旁路 --best-effort 绝不阻塞主台账）：
FLOW_METRICS=~/.agents/skills/flow/scripts/flow_metrics.py
python3 "$FLOW_METRICS" ensure-table
python3 "$FLOW_METRICS" sync <deliverable_id> --stage TESTING [--inc-hotfix] --best-effort
python3 "$FLOW_METRICS" sync <deliverable_id> --stage CLOSED --prod-verdict GREEN --prod-defects 0 --best-effort
python3 "$FLOW_METRICS" summary [--json]

# 读取实施方案最新内容与 revision_id（默认 --revision-id -1）
lark-cli docs +fetch --doc "<impl_url>" --doc-format markdown --as user
```

接力窗口退出对账统一走只读脚本 `~/.agents/skills/flow/scripts/check_relay.py --meta <meta.json> --state <orch_dir>/STATE.md --relay-id <relay_id> [--repo <repo> --prev-head <sha>]`（输出客观布尔状态，防非 0 退出后误信旧 `CONTINUE`）。

## 4. 轻量化下游交接、证据契约与 `deploy_test` 插槽

下游技能无需感知 `/flow` 存在；`/flow` 仅在调用边界按统一概念契约收发上下文与证据：

- **Inputs**：`deliverable_id`、`sources`（PRD / `impl_ref`）、`targets`（repo/branch/锚点）、`constraints`（不可越界约束）、`artifacts`（如 `<test_dir_root>/<deliverable_id>/{context-pack.md,matrix.md}`）。
- **Outputs（统一证据契约）**：`result`（`PASS | FAIL | FUSE | BLOCKED | SKIPPED`）、`target`（仓库/服务/端侧目标）、`subject`（被验证对象锚点：`feature_sha` / `verified_code_sha` / `deploy` 锚点 `<sha> | preview:<hash> | pkg:<hash> | na`）、`scope`（覆盖范围与跳过原因）、`evidence`（报告/产物路径或链接）、`code_changed`（审查/修复类布尔标记）及未闭项清单。

**交付出口与证据判定表（唯一权威基准）**：

| 场景 | 必须具备的有效证据 | 台账收口动作（零扩表） |
|---|---|---|
| 远程服务端（Java / Go / C++） | 代码→运行镜像/提交可追溯且单版本就绪 + 终验/门禁全 PASS | `--status TESTING` + `--deploy-sha <sha>` + `--set-test-date` |
| Web / H5 Preview | 代码→构建资源 `preview:<hash>` 可追溯 + 关键路径 E2E PASS | `--status TESTING` + `--deploy-sha preview:<hash>` + `--set-test-date` |
| 本地 SDK / CLI（`delivery_exit=VERIFIED`） | 当前 `HEAD` 全部必跑构测与本地验证 PASS | `--status TESTING` + `--deploy-sha na`（**禁写 `提测日期`**） |
| 产包 + 人工真机（`VERIFIED` + `human_gate`） | 构建包 `pkg:<hash>` + 绑定该锚点的人工签收 PASS | `--status TESTING` + `--deploy-sha pkg:<hash>`（**禁写 `提测日期`**） |
| 跨仓 / 全栈联动 | 全部参与仓各自证据有效 + 交付级联合 E2E PASS | 仅由外层统一落账（禁单仓提前改整行状态） |
| 必需能力缺失 / 待签收 | 缺口原因与解除条件 | `--blocker-exec "..."` 保持 `BLOCKED`（不耗修复配额） |

**可插拔 4 动作 `deploy_test` 槽位**（面向需要远程部署的后端服务，兼容 `glab-mr` / GitLab API / CI CLI / `manual`；Java 微服务 `rollout.json`/`verdict` 完整细节见 [`profiles/java-microservice.md`](profiles/java-microservice.md)）：

| 子命令 | 契约要求 |
|---|---|
| `submit` | 白名单校验目标服务/任务（单批 ≤ 4）；硬锁定目标环境与分支为 `test`（**严禁构建个人特性分支、严禁任何 `prod`/`master` 目标，严禁将 `test` 反向合回特性分支**）；合并前快照旧版本基线、合入触发构建并落盘 `deploy_sha` 与追溯记录（鉴权失效 401 或合并冲突返回退出码 `2` 报 `BLOCKED`） |
| `status` | 查询并返回当前部署/流水线或 MR 状态（仅过程观测，不作为发布完成凭证） |
| `wait-rollout` | 按 `submission_id` 轮询直到全部目标满足：新版本生效且单版本无混跑、在线实例全 Ready、启动日志命中且可追溯至本次 `deploy_sha`；输出 `<rollout.json>` |
| `verify-rollout` | **单次核验部署版本判据**：支持全局或逐服务 `--expected-tag`；核验在线版本单版本全 Ready，并校验 `verified_code_sha → deploy_sha` 祖先链与可追溯构建记录 |

> **可选 L1 未映射用例缺口补齐**：首轮本地集成测试后、门禁前若 `matrix.md` 仍有未映射的本地范围 `TC-*` 行，可追加一次定向补齐（补测绑定或标注客观 `BLOCKED`/`SKIPPED`）；**修改测试代码须重跑构测并 commit/push，刷新 `feature_sha` 后再进阶段 C**。

> **可选事件通知**：若本机已安装 `dev-flywheel`，在达成 `TESTING`/`VERIFIED` 里程碑或命中 `FUSE`/`BLOCKED` 时，可调用 `dev-flywheel notify-event --title "<标题>" --status <ok|warn|error> --deliverable "<deliverable_id>" --body "<摘要>"`。

## 5. 串行多 AGY 自适应接力与分阶段收尾调用参考

`/flow deliver` 按阶段职责分段拉起干净子会话，防长链路超时或上下文爆仓：编码期自适应拆批与换窗由 `orchestrator` 决策，`<orch_dir>/STATE.md`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`）为唯一交接契约；收尾期按外部证据（`feature`/`verified`/`deploy` 锚点与门禁报告）幂等短路：

```bash
# 1) 编码阶段（orchestrator 强主控用 gemini-4-carbon-high；其下 coder/fixer 默认 gemini-4-neon-high；固定 --out-dir 便于提取 conversation_id）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="code" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --model gemini-4-carbon-high \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --out-dir "<orch_dir>/relays/<relay_id>" \
  --prompt-file "<orch_dir>/relay-prompt.md"

# 2) 阶段 A 整 diff 终审修复（默认 gemini-4-neon-high，按仓 Hook 配置或 --hook-files 启用门禁）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="review" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/tail-review-prompt.md"

# 3) 阶段 B 文档/用例 & 阶段 C 目标交付/终验（非源码修改固定传 --skip-repo-hook，兼容旧别名 --skip-java-hook）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="verify" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --mode accept-edits --skip-repo-hook \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/tail-verify-prompt.md"

# 4) C5 代码 Bug 回流修复（优先热续接上一次干净退出的 orchestrator 并显式锁主控模型；无可用会话则去掉 --conversation 冷接力）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="l2-fix" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --conversation "<last_orch_conversation_id>" \
  --model gemini-4-carbon-high \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --out-dir "<orch_dir>/relays/<relay_id>" \
  --prompt-file "<orch_dir>/l2-fix-prompt.md"
```

- **调用契约**：编码接力传 `<orch_dir>`、`relay_id`、冻结 `impl.md` 与人类拍板（`orchestrator` 独占维护 `STATE.md`，`baseline.md`/`pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需检索）；外层记录最近干净退出的 `orchestrator` `conversation_id`（取自 `<orch_dir>/relays/*/meta.json`）供 `l2-fix` 优先热续接；运行期 `matrix.md` 放 `<test_dir_root>/<deliverable_id>/`，首次校验通过的只读基线锚点固化于 `~/.local/state/agent-flow/baselines/<deliverable_id>/matrix.baseline.md`（防清 `/tmp` 与防降级）；多仓产物按 repo 隔离，交付级 `matrix.md` 统一分配稳定 `TC-<digits>` ID 防合并碰撞。
- **退出路由与收尾规则**：权威定义见 [`../SKILL.md`](../SKILL.md) §2.2–§2.3，本文件不再重复描述。
