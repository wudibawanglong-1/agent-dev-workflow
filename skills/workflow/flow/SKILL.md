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
3. **直调 `lark-cli` 与幂等写入**：直接调用 `lark-cli`（统一 `--as user`，校验返回 `ok == true`），不引入重型 Python 状态机。飞书 Base **不是分布式锁**（保持单仓单分支单主控，禁止在 Base 自建租约）；Wiki 与 Base 写操作非原子，统一先按 `deliverable_id` 查询再创建/复用。
4. **交付粒度 = 独立发版边界**：1 行台账 = 1 个独立发版交付单元（`deliverable_id`）；同批一起发的多仓共享 1 行，独立发版的分卷拆为多行。

---

## 命令 1：`/flow new <PRD URL or topic> [deliverable_id]`

设计窗口入口：初始化或复用需求目录与台账行，原地衔接 `prd-to-design`。

1. **读取配置与幂等定位**：读取 `${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（若未设置且不存在，则回退读取 `~/.config/agent-req/feishu.json`）。未传 `deliverable_id` 时从 PRD/主题生成简短稳定 ID（如 `<req_id>` 或 `<req_id>-part-a`）。先在 Base 按 `deliverable_id` 查询并在 `active_folder_node_token`（`活跃需求`）下列子节点匹配：已存在则复用，绝不重复建行或建目录。
2. **初始化节点与台账**：不存在时在 `活跃需求` 下创建 Wiki 目录节点 `<deliverable_id> <title>`，并在 Base 新增行：`deliverable_id`、`req_id`、`title`、`status=["DESIGN"]`、`workspace_url=<新节点纯文本 https://... URL>`（**严禁**写入 Markdown `[url](url)` 链接）。
3. **原地交接设计**：直接在当前交互窗口进入 `prd-to-design`（**零嵌套、不开额外套壳层**），全程由 `prd-to-design` 自行维护其只读摸底、澄清、双审与封板流程。
4. **封板落账**：用户确认设计封板后，核验 `技术实施方案`（及可选 `技术评审稿`）位于 `workspace_url` 下，读取实施方案当前 `revision_id`，写回 Base：`impl_ref="<impl_url> @rev:<revision_id>"`、`status=["READY"]`、清空 `blocker`（`null`），并输出一行交接指令：
   ```text
   /flow deliver <deliverable_id>
   ```

---

## 命令 2：`/flow deliver <deliverable_id>`

交付窗口入口（**幂等对账续跑**，不另设 `/flow resume`）：每次调用都先以真实世界对账，再沿前置条件清单自动推进，直到提测绿灯或命中 4 类停机条件之一。

### 2.1 启动对账与版本安全门禁

1. 读取配置与 Base 行（校验行存在、`impl_ref` 非空；若状态已是 `CLOSED`/`CANCELLED` 则停止确认）。
2. **外部真相对账**：按 `(deliverable_id, repo)` 显式解析 `<orch_dir>`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`），核对仓库、分支、Git 祖先关系、worktree/`HEAD`/远端 push 状态、现有测试目录产物（`<test_dir_root>/<deliverable_id>/`，`test_dir_root` 默认 `/tmp/flow-test` 或取自配置 `adapters.test_dir_root`）以及 `preflight_cmd` 可用性；编码 `DONE` 与收尾交付分别对账，已满足的 `TESTING` 凭匹配 SHA 证据直接短路并**保留原 `提测日期`**。
3. **实施稿修订安全门禁（防静默按未审版本编码）**：通过 `lark-cli docs +fetch` 拉取最新 `技术实施方案` 并比对 `revision_id` 与 Base `impl_ref`：
   - 修订号一致 → 直接继续；
   - 存在更新的 `revision_id` → 做语义 diff：仅措辞/排版微调则静默更新 `impl_ref` 后继续；若涉及外部契约、DB/索引、业务不变量或分期边界变更，立即停机交用户确认后再更新 `impl_ref`。
4. 更新 Base：`status=["DELIVERING"]`、`blocker=null`。

### 2.2 串行多 AGY 自适应接力交付（极薄外层主控）

适配器优先取 `feishu.json` `adapters`，缺省回退本地快捷路由。`/flow deliver` 充当极薄外层控制器，自适应拆批与安全边界换窗交由 `orchestrator` 决策（清晰任务自然单窗跑完；仅在 `orchestrator` 安全边界换窗时串行拉起新 `run_agy.sh --mode accept-edits`，见 `references/delivery-contract.md`）：

1. **分支与基线就绪**：确保干净特性分支/worktree 就绪，核验仓库、分支、`impl_ref` 与 Git 祖先关系，新创建或更新目标时回写 Base `targets`（同一文本列区分 `feature_sha` 与 `deploy_sha`，不增列）。**不把 `baseline.md` 全卷复制进 `<orch_dir>`**（仅冻结 `impl.md` 为主输入；`baseline.md` 与 `pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需点查）。
2. **编码接力循环（`orchestrator` 自适应换窗）**：显式传入 `<orch_dir>`、本次 `relay_id`、冻结 `impl.md`（`未决项 == 0` 且范围清晰时免 Plan 确认）与 `<orch_dir>/STATE.md`（仅当主控决定交由外层 `adapters.review_loop_skill` 终审时，才注明**跳过 `orchestrator` Step 5 整 diff 复审**，避免重复审查）。若 `STATE.md` 已是 `DONE` 且匹配当前 `HEAD`、`impl_ref` 且无活跃 worktree，直接短路跳过编码；从 `FUSE`/`BLOCKED` 恢复时，先将人工拍板写入 `common.md` 并清空 `STATE.md` 过期 `阻塞/待拍板` 再拉起。每次 `run_agy.sh` 返回后**严格按序路由**（详见 `references/delivery-contract.md` §5）：
   - ① 先检查 wrapper `exit` / `failure_kind` 并确认 `worktree.sh list` 无存活写入者；
   - ② 瞬态 `network|timeout` 在核对 worktree/Git 干净后最多原地重试 **2 次**新窗；`quota` 或其他非瞬态 `exit != 0` 立即 `BLOCKED` 停机（**严禁**落入过期 `CONTINUE`；新写入的 `FUSE`/`BLOCKED` 仍正常停机）；
   - ③ 仅当 `STATE.md` 存在、`checkpoint: FINAL` 匹配当前 `relay_id` 且有实质进展（`HEAD` 或批次表推进；连续 ≥2 次零进展 `CONTINUE` → `BLOCKED`）时，才接受 `CONTINUE`（拉新窗）或 `DONE`（进收尾交付）；
   - ④ 命中 `FUSE | BLOCKED` 写 Base `blocker`（可选 `dev-flywheel notify-event`）停机交用户。
3. **收尾交付（Delivery Tail，独立于编码 `DONE`，幂等可重放）**：拉起全新 `run_agy.sh --mode accept-edits --skip-java-hook`（外层收尾窗口保持 `--skip-java-hook` 防文档/用例/L2 任务退出时 Stop Hook 误扫全仓；`review-loop` 的 Java Fixer 仍按 `--hook-files` 局部启用 Hook），重放前先查 Wiki 子节点复用、查现有部署/rollout 状态并复用匹配 SHA 证据：
   - **整 diff 终审与质量门禁（主控按需自适应调用 `adapters.review_loop_skill`）**：
     - 配置了 `adapters.review_loop_skill`（如 `review-loop`）**不等同于每单必跑**，由主控按风险信号判定：
       - **触发 `review-loop`**：改动规模大/跨模块耦合高（单批审不足以覆盖跨批交互）、存在未经 `orchestrator` 独立批审的增量提交、高风险资损/并发改动未过终审，或用户显式要求终审抛光 → 按无头契约运行（`--committed-only --rounds 2`，透传 `<orch_dir>/{impl.md,common.md}` 与 `--out-dir <orch_dir>/review-loop/`）；命中 `FUSE`/`BLOCKED` 停机写 Base `blocker`；若 `PASS` 且 `code_changed == true`，**必须重跑构测与仓内质量门禁 + commit/push + 刷新 `feature_sha`** 后继续；
       - **跳过 `review-loop`**：已通过 `orchestrator` 逐批独立 `/gpt` 验收全绿且同生产 diff 已过轻量整 diff 复审（或仅新增/修改 `src/test/**`、零路径交集 `origin/master` merge）→ 仅核验仓内质量门禁与远端已 push（记 `feature_sha`）。
   - **上线文档 + 测试用例并行生成**：先按标题查 `workspace_url` 下子节点（存在则复用/更新，禁重复建），并行派发 `adapters.release_doc_skill` 与 `adapters.qa_cases_skill`（默认 `gen-test-case`，纯数字 `TC-<digits>` 矩阵落盘 `<test_dir_root>/<deliverable_id>/matrix.md`）；二者需联网只读核查、访问本地凭据、写飞书及落盘临时矩阵，须使用 `run_gpt.sh --sandbox danger-full-access --skip-java-hook`（**禁传 `--sandbox read-only`**，仅纯静态代码审查用 `read-only`）。若 `release-doc` 实证存在**阻塞上线**失败项（如脏数据未清），须在提测汇报置顶并以 `[上线阻塞]` 保留在 Base `blocker` 中直至上线前解除。
   - **L1 本地集成测试 + 可选缺口补齐**：使用 `<test_dir_root>/<deliverable_id>/context-pack.md`（若配置 `adapters.context_pack_cmd` 则先生成）与 `matrix.md` 在隔离 worktree/干净工作区执行 `adapters.l1_skill`；若缺口补齐修改/新增测试代码，**必须重跑检查 + commit/push + 刷新 `feature_sha`（同时重跑 0-Token `context-pack` 避免 L2 拿旧 SHA 包）**后再进入部署与验证。
   - **可插拔 `deploy_test` 与 L2 黑盒验证**：`test` 分支合并归属 `deploy_test` 适配器（若无适配器则暂停 `BLOCKED` 由人工合入 `test` 并触发部署，回填 `deploy_sha` 后重跑继续）。有适配器时按序执行 `submit`（硬锁 `test` + 白名单，禁碰 `prod`）→ `status` → `verify-rollout`；**放行校验要求已部署业务提交 `verified_code_sha`（通常即 `feature_sha`）是 `deploy_sha` 的祖先且实时运行镜像对齐 `deploy_sha`**（当分支 `HEAD` 相对之仅增 `src/test/**` 或零路径交集的 `origin/master` merge 时不误拦，报告中显式标注差异）。L2 先跑 0-Token `adapters.preflight_cmd`，通过后跑 `adapters.l2_skill`；**仅当同时满足** `adapters.matrix_report_cmd --require-pass` 通过、`UNKNOWN == 0` 且上述祖先/rollout 校验一致时认定 PASS；**任何重跑 L2 都须同步刷新 Base `targets` + `blocker`（严禁半写）**。
4. **提测落账**：**仅在**测试环境 `verify-rollout` 且 `matrix-report --require-pass` 全部 PASS 后，更新 Base：`status=["TESTING"]`、`targets`（含 `feature_sha` 与 `deploy_sha`）、`提测日期`（仅未设置时写当日，已 `TESTING` 保留原值）、`blocker`（有未解除 `[上线阻塞]` 项则保留，无则写 `null`）。未过门禁严禁落 `TESTING`。

### 2.3 四类精确停机条件

命中任一条件立即停止自动推进，把 **`[类型] 具体原因｜下一步动作`** 写入 Base `blocker` 字段并向用户汇报（待解决后重跑 `/flow deliver <deliverable_id>` 即可幂等续跑）：

| 类型 | 触发条件 | 处置纪律 |
|---|---|---|
| **1. 决策熔断｜契约/范围冲突** | 需修改已封板 `impl` 的外部契约、DB Schema、业务规则或分期拆分 | 停止编码/修复，呈交冲突点等用户拍板并同步更新 `impl_ref` |
| **2. 决策熔断｜修复不收敛** | 同一根因历经 **2 轮** 自动修复仍失败 | 保留现场与报告路径，交用户裁决 |
| **3. 决策熔断｜高危/生产操作** | 任何 `prod` 操作，或需人工介入的配置中心/SQL/移动端 UI 操作 | 严禁越权代执行，列明精确人工步骤 |
| **4. 执行阻塞（`BLOCKED`）** | 缺鉴权/Scope、测试环境未部署、共享测试账号被占、关键用例 `BLOCKED` | 干净暂停/跳过，**绝不消耗代码修复配额**，也不伪装成架构决策 |

---

## 命令 3：`/flow close <deliverable_id>`

上线确认与归档收口：

1. **人工确认上线事实**：必须向用户核实生产已上线及准确上线日期（**严禁**凭分支合并或测试通过自动推断生产发布）。
2. **更新台账**：回写 Base：`status=["CLOSED"]`、`上线日期=<确认上线日期>`、`blocker=null`。
3. **归档 Wiki 节点**：按 `archive_month_format`（默认 `%Y%m`）在 `space_id` 根目录查找对应 `YYYYMM` 归档节点（不存在则创建），执行 `lark-cli wiki +move --node-token <src> --target-parent-token <dst> --as user --format json`（**切勿传 `--space-id`**）将 `<deliverable_id>` 节点从 `活跃需求` 移入 `YYYYMM` 下。
4. **明确不做的两件事**：
   - **不强制删除**本地 Git worktree（交由 `worktree.sh land` 或用户自行清理，避免误删未推送工作）；
   - **不自动关闭**生产发布观测（`adapters.release_watch_skill` 按其自身观测周期独立结项）。
