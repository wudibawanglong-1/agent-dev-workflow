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
| `status` | SingleSelect | `DESIGN` \| `READY` \| `DELIVERING` \| `TESTING` \| `CLOSED` \| `CANCELLED`（写入传单元素数组如 `["READY"]`；历史遗留 `RELEASED` 视作已上线事实，禁自动降级） |
| `workspace_url` | URL / Text | `活跃需求/<deliverable_id> <title>` Wiki 节点纯文本 URL（`https://...`，**严禁**写入 Markdown `[url](url)` 链接；注意飞书回读文本列时可能自动转为 `[https://...](https://...)`，解析时须剥离 Markdown 链接外壳） |
| `impl_ref` | Text | 已确认封板的实施方案链接与修订号（如 `<url> @rev:<revision_id>`；同批涉及多卷 SSOT 时逐份列出并核对） |
| `targets` | Text | 目标仓库/分支与三 SHA（零新增列，多仓按行分隔并由 `flow_feishu.py patch --repo` 局部合并）：`repo-a@feat/xxx (feature=<feature_sha>, verified=<verified_code_sha>, deploy=<deploy_sha>)` |
| `blocker` | Text | 区分**执行阻塞**（解除后移除）与**`[上线阻塞]`**（取得解除证据后移除）；多仓传 `--repo <repo>` 自动加 `[<repo>]` 作用域防互踩；无未闭项时传 `null` |
| `提测日期` | DateTime | **仅在** `test` 环境 `verify-rollout` + 必跑验证 PASS 后写入（`YYYY-MM-DD 00:00`） |
| `上线日期` | DateTime | **仅在** 用户确认生产已上线后写入（`YYYY-MM-DD 00:00`） |

## 3. 无状态辅助脚本（`flow_feishu.py` & `check_relay.py`）

Base/Wiki 常规读写统一走 `~/.agents/skills/flow/scripts/flow_feishu.py`（自动读取配置、`--as user --json`、剥离 Markdown 自动链接外壳、包装单选数组、按 `--repo` 局部合并 `targets` 与隔离 `blocker`、保持 `提测日期` 只写一次、保护 `[上线阻塞]`、`wiki +move` 不传 `--space-id` 并串行重试 `1254291`；不含流程判断）：

```bash
FLOW_FEISHU=~/.agents/skills/flow/scripts/flow_feishu.py
python3 "$FLOW_FEISHU" status [--check-rev] [--json]
python3 "$FLOW_FEISHU" get <deliverable_id>
python3 "$FLOW_FEISHU" init <deliverable_id> --req-id <req_id> --title "<title>" [--prd-url "<PRD_URL>"] [--meeting-url "<URL>"] [--source-text "<要点>"]
python3 "$FLOW_FEISHU" sync-decisions <deliverable_id> --doc "<PRD_URL>" --file <decisions.md> [--fallback-doc "<workspace_url>"]
python3 "$FLOW_FEISHU" patch <deliverable_id> --status DELIVERING --repo <repo> --branch <branch> --feature-sha <sha> --verified-sha "" --deploy-sha "" --clear-exec-blocker
python3 "$FLOW_FEISHU" patch <deliverable_id> --repo <repo> --verified-sha <sha>
python3 "$FLOW_FEISHU" patch <deliverable_id> --repo <repo> --deploy-sha <sha>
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

## 4. 轻量化下游交接契约与 `deploy_test` 插槽

下游技能无需感知 `/flow` 存在；`/flow` 仅在调用边界按以下概念契约收发上下文：

- **Inputs**：`deliverable_id`、`sources`（PRD / `impl_ref`）、`targets`（repo/branch/SHA）、`constraints`（不可越界约束）、`artifacts`（如 `<test_dir_root>/<deliverable_id>/{context-pack.md,matrix.md}`）。
- **Outputs**：结论枚举 `PASS | FAIL | FUSE | BLOCKED | SKIPPED`、已验证 `SHA/image`（审查类附 `code_changed`）、证据链接/报告路径、未闭项清单。

**可插拔 4 动作 `deploy_test` 槽位**（兼容 `glab-mr` / GitLab API / Coding / `manual`，统一同一 CLI 接口）：

| 子命令 | 契约要求 |
|---|---|
| `submit` | 白名单校验目标服务/任务（单批 ≤ 4）；硬锁定目标环境与目标分支为 `test`（**严禁构建个人特性分支、严禁任何 `prod`/`master` 目标，且严禁将 `test` 反向合回特性分支**）；`--provider glab-mr` 自动快照合并前各目标服务当前 VMP 镜像 tag（`baseline_tags`），推送特性分支至 `gitlab` remote，创建/复用 `feature -> test` MR 并带 `--sha <feature_sha>` 自动合入触发 Jenkins 构建，同时拉回 `gitlab/test` 落盘 `deploy_sha` 与 MR 追溯信息（未登录 401 或合并冲突返回退出码 `2` 报阻塞）；其他 provider 校验 `verified_code_sha` 已是远端 `test` 祖先 |
| `status` | 查询并返回当前部署/流水线或 MR 状态（仅作过程观测，不作为发布完成凭证） |
| `wait-rollout` | 结合 `submit` 落盘的 `submission_id`（含 `baseline_tags`、`feature_sha`、`deploy_sha`、MR 追溯记录）定时轮询 VMP 与 TLS，等待全部目标服务满足：① 在线 Pod 全 Ready 且单版本无混跑；② 镜像 tag 已变为不同于 `baseline_tags[svc]` 的新版本（支持多服务各自独立递增构建号）；③ TLS `Started` 启动日志命中当前 Ready Pod；通过后输出直接兼容终审门禁 `verdict --deploy-state` 的 `rollout.json` |
| `verify-rollout` | **单次核验部署版本判据**：支持全局 `--expected-tag <tag>` 或逐服务 `--expected-tag svc=tag`；校验实时运行镜像与在线 Pod 全部 Ready、单版本无混跑，并可配合 `verdict` 核验 `verified_code_sha → deploy_sha` 祖先链与可追溯构建记录 |

> **最终提测 / L2 放行判据（唯一事实源）**：须先通过 `wait-rollout` / `verify-rollout` 实证在线版本并生成 `<rollout.json>`，再完成 L2 验证并满足终审门禁 `verdict`（内部联动 `matrix_report_cmd --require-pass`、存在非易失 `matrix.baseline.md` 时**必传 `--baseline-matrix`**、`--deploy-state <rollout.json>` 与 `--leak-scan <report.md>`）退出码 `0`、`UNKNOWN == 0` 且无基线降级/删行，方可认定 `PASS` 并落账 `TESTING`。

> **可选 L1 未映射用例缺口补齐**：在 `$gen-test-case` 生成 `matrix.md` 并完成首轮 L1 集成测试后、调用 `matrix_report_cmd` 门禁前，若 `matrix.md` 仍存在未映射到测试方法或证据的 L1 范围 `TC-*` 行，可追加一次定向补齐（补充/绑定对应 L1 自动化测试，或显式注明 `BLOCKED`/`SKIPPED` 客观原因），避免因漏映射导致 `UNKNOWN > 0`；**若补齐修改或新增了测试代码，必须重跑构测并 commit/push，同时刷新 `feature_sha` 后再执行 `deploy_test` / `verify-rollout`**。

> **可选事件通知**：若本机已安装 `dev-flywheel`，`/flow deliver` 在达成提测里程碑（`TESTING`）、命中决策熔断或执行阻塞（`BLOCKED`）时，可调用 `dev-flywheel notify-event --title "<标题>" --status <ok|warn|error> --deliverable "<deliverable_id>" --body "<摘要>"` 发送本人私聊提醒。

## 5. 串行多 AGY 自适应接力与分棒收尾（Serial Multi-AGY Relay & Staged Tail）调用参考

`/flow deliver` 外层按阶段职责分棒拉起干净子会话，避免单子窗口长链路超时或上下文爆仓：编码期自适应拆批与安全边界换窗由 `orchestrator` 决策，按 `(deliverable_id, repo)` 解析 `<orch_dir>/STATE.md`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`）为唯一交接契约；收尾期拆分为独立幂等短棒，按外部证据（`feature_sha` / `verified_code_sha` / `deploy_sha` / `matrix-report`）自动短路已过阶段：

```bash
# 1) 编码接力棒（orchestrator 强主控用 gemini-4-carbon-high 负责拆批与 ROI 分诊；其下 coder/fixer 保持默认 gemini-4-neon-high）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="code" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --model gemini-4-carbon-high \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/relay-prompt.md"

# 2) Tail-A 整 diff 终审修复棒（默认 gemini-4-neon-high，保留或按 --hook-files 启用 Java Hook）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="review" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/tail-review-prompt.md"

# 3) Tail-B 文档/用例生成 & Tail-C 测试前置/部署/L2 验收棒（默认 gemini-4-neon-high，非编改 Java 固定传 --skip-java-hook）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="verify" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --mode accept-edits --skip-java-hook \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/tail-verify-prompt.md"

# 4) L2 疑似服务端 Bug 回流修复棒（优先热续接上一次干净退出的 orchestrator 会话；无可用会话或触发换窗时去掉 --conversation 改用 --model gemini-4-carbon-high 同 <orch_dir> 冷接力）
FLOW_DELIVERABLE_ID="<deliverable_id>" FLOW_STAGE="l2-fix" \
~/.agents/skills/agy/scripts/run_agy.sh \
  --conversation "<last_orch_conversation_id>" \
  --mode accept-edits \
  --cwd "<repo_root>" \
  --prompt-file "<orch_dir>/l2-fix-prompt.md"
```

- **调用契约**：编码接力传入 `<orch_dir>`、本次 `relay_id`、冻结 `impl.md` 与人类新拍板（`orchestrator` 独占维护 `STATE.md` 检查点，`baseline.md`/`pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需检索）；外层记录最近一次干净退出的 `orchestrator` `conversation_id`（取自 `<orch_dir>/relays/*/meta.json`）供 `l2-fix` 优先热续接；运行期 `matrix.md` 放 `<test_dir_root>/<deliverable_id>/`（兼容项目测试适配器），首次校验通过的只读基线锚点 `matrix.baseline.md` 固化于本地非易失 `~/.local/state/agent-flow/baselines/<deliverable_id>/matrix.baseline.md`（防清 `/tmp` 与防飞书文档被人工改降级）；多仓产物按 repo 隔离，交付级 `matrix.md` 统一分配稳定 `TC-<digits>` ID 防合并碰撞。
- **退出路由与收尾规则**：权威定义见 [`../SKILL.md`](../SKILL.md) §2.2–§2.3，本文件不再重复描述。
