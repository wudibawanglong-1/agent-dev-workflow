---
name: flow
description: 需求全生命周期极薄元控门面（轻 harness、重模型）：围绕飞书多维表格粗粒度台账与个人知识库目录，以 `/flow new`、`/flow deliver`、`/flow close` 三个幂等命令串联设计（`prd-to-design`）、编码交付（`orchestrator`）、用例/上线文档、L1/L2 验收、测试环境部署插槽与上线归档；仅 `/flow` 写台账，下游技能保持 100% 独立无耦合。
argument-hint: "new <PRD链接或主题> [deliverable_id] | deliver <deliverable_id> | close <deliverable_id>"
metadata:
  author: zsy
  version: '2.0.0'
---

# 需求全生命周期门面（`flow`）

定位为**无状态生命周期门面**，而非大一统编排器。读取本地静态坐标配置 `${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（不存在时回退至 `~/.config/agent-req/feishu.json`；Schema、列定义、`lark-cli` 约定与适配器插槽见 [`references/delivery-contract.md`](references/delivery-contract.md)）。

## 硬不变量（反单体、单一事实源）

1. **台账唯一写者**：只有 `/flow` 读写飞书多维表格台账；所有下游技能（`prd-to-design`、`orchestrator`、`review-loop`、`gen-test-case` 及本地配置的上线文档 / L1 / L2 / 发布观测技能）保持 **100% 独立可单跑、零台账钩子**。
2. **每类事实唯一 SSOT**：飞书 = 需求索引与面向人文档；Git = 代码/分支/SHA；Surefire/JSONL = 测试结果；实时发布校验 = 测试环境已部署镜像；观测系统 = 线上发布观测。**严禁**把细粒度编码批次状态或会话 ID 镜像进飞书台账。
3. **无状态脚本封装 `lark-cli` 细节与幂等写入**：Base/Wiki 常规读写统一走 `python3 ~/.agents/skills/flow/scripts/flow_feishu.py`（只封装 `--as user --json`、URL 剥壳、单选数组、`提测日期` 只写一次、保护 `[上线阻塞]`、`wiki +move` 不传 `--space-id` 与 `1254291` 重试，不含流程判断逻辑）；读取文档正文等操作直调 `lark-cli --as user`。飞书 Base **不是分布式锁**（保持单仓单分支单主控，禁止在 Base 自建租约）；Wiki 与 Base 写操作非原子，统一先按 `deliverable_id` 查询再创建/复用。
4. **交付粒度 = 独立发版边界**：1 行台账 = 1 个独立发版交付单元（`deliverable_id`）；同批一起发的多仓共享 1 行，独立发版的分卷拆为多行。

---

## 命令 1：`/flow new <PRD URL or topic> [deliverable_id]`

设计窗口入口：初始化或复用需求目录与台账行，原地衔接 `prd-to-design`。

1. **读取配置与幂等定位**：读取 `${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（若未设置且不存在，则回退读取 `~/.config/agent-req/feishu.json`）。未传 `deliverable_id` 时从 PRD/主题生成简短稳定 ID（如 `<req_id>` 或 `<req_id>-part-a`）。先在 Base 按 `deliverable_id` 查询并在 `active_folder_node_token`（`活跃需求`）下列子节点匹配：**若已存在且已离开 `DESIGN`（如 `DELIVERING`/`TESTING`/`CLOSED`），仅返回当前真实阶段与下一动作，严禁回退状态或覆盖 `blocker`**；仅明确要求重新设计时才重开。
2. **初始化节点与台账**：不存在时调用 `flow_feishu.py init <deliverable_id> --req-id <req_id> --title "<title>"`（幂等在 `活跃需求` 下创建 Wiki 目录节点并写入 `DESIGN` 台账行）。
3. **原地交接设计**：直接在当前交互窗口进入 `prd-to-design`（**零嵌套、不开额外套壳层**），全程由 `prd-to-design` 自行维护其只读摸底、澄清、双审与封板流程。
4. **封板落账与可选自动开交付窗**：用户确认设计封板后，核验 `技术实施方案`（及可选 `技术评审稿`）位于 `workspace_url` 下，读取实施方案当前 `revision_id`，调用 `flow_feishu.py patch <deliverable_id> --impl-ref "<impl_url> @rev:<revision_id>" --status READY --clear-exec-blocker`，并输出一行交接指令：
   ```text
   /flow deliver <deliverable_id>
   ```
   若用户明确要求「封板并开窗交付」，调用 `python3 ~/.agents/skills/flow/scripts/handoff_window.py <deliverable_id> --title "<需求短名>"`（自动创建并命名 `<需求短名>-orch`、继承项目、锁定模型且幂等防重；仅说「封板」时不擅自开写，脚本返回非 0 时退回上面那行手动指令）。

---

## 命令 2：`/flow deliver <deliverable_id>`

交付窗口入口（**幂等对账续跑**，不另设 `/flow resume`）：每次调用都先以真实世界对账，再沿前置条件清单自动推进，直到提测绿灯或命中 4 类停机条件之一。

### 2.1 启动对账与版本安全门禁

1. 读取配置与 Base 行（校验行存在、`impl_ref` 非空；若状态已是 `CLOSED`/`CANCELLED` 或已上线历史态 `RELEASED` 则停止确认，禁回退 `DELIVERING`）。
2. **外部真相对账**：按 `(deliverable_id, repo)` 显式解析 `<orch_dir>`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`），测试产物多仓时按 repo 隔离（单仓 `<test_dir_root>/<deliverable_id>/`）。核对仓库、分支、Git 祖先关系、worktree/`HEAD`/远端 push 状态、**最新有效**测试产物（同一验证范围存在更新的失败结果时，旧 `PASS` 不再有效）以及 `preflight_cmd` 可用性；编码 `DONE` 与收尾交付分别对账，仅当最新有效证据与 `verified_code_sha`/部署均匹配时 `TESTING` 才短路并**保留原 `提测日期`**。
3. **实施稿修订安全门禁（防静默按未审版本编码）**：通过 `lark-cli docs +fetch` 拉取最新 `技术实施方案` 并比对 `revision_id` 与 Base `impl_ref`（多卷实施稿逐份核对）：
   - 修订号一致 → 直接继续；
   - 存在更新的 `revision_id` → 做语义 diff：仅措辞/排版微调则静默更新 `impl_ref` 后继续；若涉及外部契约、DB/索引、业务不变量或分期边界变更，立即停机交用户确认后再更新 `impl_ref`。
4. 更新 Base：`flow_feishu.py patch <deliverable_id> --status DELIVERING --clear-exec-blocker`（自动保留未解除的 `[上线阻塞]` 项）。

### 2.2 串行多 AGY 自适应接力交付（极薄外层主控）

适配器优先取 `feishu.json` `adapters`，缺省回退本地快捷路由。`/flow deliver` 充当极薄外层控制器，自适应拆批与安全边界换窗交由 `orchestrator` 决策（清晰任务自然单窗跑完；仅在 `orchestrator` 安全边界换窗时串行拉起新 `run_agy.sh --mode accept-edits`，见 `references/delivery-contract.md`）：

1. **分支与基线就绪**：确保干净特性分支/worktree 就绪，核验仓库、分支、`impl_ref` 与 Git 祖先关系，新创建或更新目标时回写 Base `targets`（区分 `feature_sha`、`verified_code_sha` 与 `deploy_sha`，不增列）。**不把 `baseline.md` 全卷复制进 `<orch_dir>`**（仅冻结 `impl.md` 为主输入；`baseline.md` 与 `pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需检索，缺失时按需重新核验而不重跑整段设计）。
2. **编码接力循环（`orchestrator` 自适应换窗）**：显式传入 `<orch_dir>`、本次 `relay_id`、冻结 `impl.md`（**阻塞编码的未决项 == 0** 且范围清晰时免 Plan 确认）及恢复理由/人类拍板（**由 `orchestrator` 独占更新 `STATE.md`**，外层不直接覆写其检查点）。**`/flow` 托管时，通知 `orchestrator` 保留全量构测、把整 diff 终审决策权统一留给收尾交付**。恢复时区分 `STATE.md` 记录的编码完成 SHA 与当前 `feature_sha`：相等则短路跳过编码；前者是后者祖先时核对增量是否属已确认收尾变更，不盲目重跑编码。每次 `run_agy.sh` 返回后**严格按序路由**：
   - ① 先跑 `python3 ~/.agents/skills/flow/scripts/check_relay.py --meta <meta.json> --state <orch_dir>/STATE.md --relay-id <relay_id> --repo <repo> --prev-head <prev_head>` 核对客观布尔事实（`wrapper_ok`、`stale_continue`、`safe_to_trust_state`、`head_advanced`、`dirty_files_count`），并确认无存活旧写入者（`worktree.sh list` 仅枚举 worktree，不能单独证明退出；无法确认时停机）；
   - ② 瞬态失败在确认可安全重放且现场干净后做有限重试；配额耗尽或其他非瞬态 `exit != 0` 立即 `BLOCKED` 停机（**严禁**落入过期 `CONTINUE`；新写入的 `FUSE`/`BLOCKED` 仍正常停机）；
   - ③ 仅当 `STATE.md` 存在、`checkpoint: FINAL` 匹配当前 `relay_id` 且有可解释的实质进展时才接受 `CONTINUE`（拉新窗）或 `DONE`（进收尾交付）；无新增信息且重复相同动作即停机 `BLOCKED`；
   - ④ 命中 `FUSE | BLOCKED` 写 Base `blocker`（可选 `dev-flywheel notify-event`）停机交用户。
3. **收尾交付（Delivery Tail，独立于编码 `DONE`，幂等可重放）**：拉起全新 `run_agy.sh --mode accept-edits --skip-java-hook`（外层收尾窗口保持 `--skip-java-hook` 防文档/用例/L2 任务退出时 Stop Hook 误扫全仓；`review-loop` 的 Java Fixer 仍按 `--hook-files` 局部启用 Hook），重放前先查 Wiki 子节点复用、查现有部署/rollout 状态并复用匹配版本的有效证据：
   - **整 diff 终审与质量门禁（编码完成后按最终 diff 决定，单点归属 `/flow`）**：
     - 依据最终代码变化决定是否调用 `adapters.review_loop_skill`：改动大/跨模块耦合高、存在未批审增量、高风险变更未终审，或用户显式要求终审抛光 → 调用 `review-loop`（**显式传交付实际基准 `start_sha`** 与 `--committed-only`，防先合 `master` 导致空 diff 假 `PASS`；轮次预算交 `review-loop` 自身；范围变化时换新 `--out-dir` 不覆盖旧现场）。命中 `FUSE`/`BLOCKED` 停机写 Base `blocker`；若 `PASS` 且 `code_changed == true`，**必须重跑构测与仓内质量门禁 + commit/push + 刷新 `feature_sha`** 后继续；
     - 已逐批独立验收且跨批语义完整覆盖（或仅新增/修改 `src/test/**`）→ 仅核验仓内质量门禁与远端已 push（记 `feature_sha`）。
   - **上线文档 + 测试用例并行生成**：先调用 `flow_feishu.py find-child <workspace_url> "<title>"` 查子节点（存在则复用/更新，禁重复建），并行派发 `adapters.release_doc_skill` 与 `adapters.qa_cases_skill`（默认 `gen-test-case`，纯数字 `TC-<digits>` 矩阵落盘 `<test_dir_root>/<deliverable_id>/matrix.md`，首次校验通过后固化一份 `matrix.baseline.md` 防后续偷降级，仅需求/方案变更或人工确认后刷新），按实际读写/联网/凭据需求配置执行器沙箱（需联网写飞书或读本地凭据时禁用 `read-only`，非编写 Java 代码时固定 `--skip-java-hook`）。若 `release-doc` 实证存在**阻塞上线**失败项，须在提测汇报置顶并以 `--add-release-blocker` 记入 Base `blocker` 直至有解除证据。
   - **L1 本地集成测试 + 可选缺口补齐**：使用 `<test_dir_root>/<deliverable_id>/context-pack.md`（若配置 `adapters.context_pack_cmd` 则先生成）与 `matrix.md` 在隔离 worktree/干净工作区执行 `adapters.l1_skill`；若缺口补齐修改/新增测试代码，**必须重跑检查 + commit/push + 刷新 `feature_sha`（同时重跑 0-Token `context-pack` 避免 L2 拿旧 SHA 包）**后再进入部署与验证。
   - **可插拔 `deploy_test` 与 L2 黑盒验证**：统一遵循 [`references/delivery-contract.md`](references/delivery-contract.md) §4 的部署验证判据（`verified_code_sha` 是 `deploy_sha` 的祖先 + 实时运行镜像通过可追溯构建记录对齐 `deploy_sha` + 当前交付业务内容与已验证版本一致）。先跑 0-Token `adapters.preflight_cmd`，通过后跑 `adapters.l2_skill`；仅当上述验证与最新 `adapters.matrix_report_cmd --require-pass`（`UNKNOWN == 0`；存在 `matrix.baseline.md` 时透传 `--baseline-matrix`）全过时认定 `PASS`。
4. **提测落账**：**仅在**测试环境部署核验且最新 `matrix-report --require-pass` 全部 PASS 后，单次调用 `flow_feishu.py patch <deliverable_id> --status TESTING --targets "<targets>" --set-test-date YYYY-MM-DD --clear-exec-blocker`（自动保持 `提测日期` 只写一次并保留未解除 `[上线阻塞]` 项）。任何重跑 L2 出现结果变化后，再次进入 `/flow` 必须同步刷新 `targets` + `blocker` + 必要状态（严禁半写）。

### 2.3 四类精确停机条件

命中任一条件立即停止自动推进，把 **`[类型] 具体原因｜下一步动作`** 追加写入 Base `blocker` 字段（不覆盖未解除 `[上线阻塞]`）并向用户汇报（待解决后重跑 `/flow deliver <deliverable_id>` 即可幂等续跑）：

| 类型 | 触发条件 | 处置纪律 |
|---|---|---|
| **1. 决策熔断｜契约/范围冲突** | 需修改已封板 `impl` 的外部契约、DB Schema、业务规则或分期拆分 | 停止编码/修复，呈交冲突点等用户拍板并同步更新 `impl_ref` |
| **2. 决策熔断｜修复不收敛** | 编码/终审执行器判定修复不收敛（预算归属各自技能） | 保留现场与报告路径，交用户裁决 |
| **3. 决策熔断｜高危/生产变更** | 任何**未授权的 `prod` 变更**，或需人工介入的配置中心/SQL/移动端 UI 操作（已授权只读排查按原权限执行） | 严禁越权代执行，列明精确人工步骤 |
| **4. 执行阻塞（`BLOCKED`）** | 缺鉴权/Scope、测试环境未部署、共享测试账号被占、关键用例 `BLOCKED` | 干净暂停/跳过，**绝不消耗代码修复配额**，也不伪装成架构决策 |

---

## 命令 3：`/flow close <deliverable_id>`

上线确认与归档收口：

1. **人工确认上线事实**：必须向用户核实生产已上线及准确上线日期（**严禁**凭分支合并或测试通过自动推断生产发布）。
2. **幂等更新与归档**：分别核验 Base 上线日期与 Wiki 节点所在父目录，仅补齐缺失动作——未写时调用 `flow_feishu.py patch <deliverable_id> --status CLOSED --set-release-date YYYY-MM-DD`（仅在确认无未解除上线阻塞时加 `--clear-release-blocker`）；节点未归档时调用 `flow_feishu.py archive <deliverable_id>`（自动按 `archive_month_format` 定位或创建 `YYYYMM` 并安全移入）。
3. **明确不做的两件事**：
   - **不强制删除**本地 Git worktree（交由 `worktree.sh land` 或用户自行清理，避免误删未推送工作）；
   - **不自动关闭**生产发布观测（`adapters.release_watch_skill` 按其自身观测周期独立结项）。
