---
name: flow
description: 需求全生命周期极薄元控门面（轻 harness、重模型）：围绕飞书多维表格粗粒度台账与个人知识库目录，以 `/flow new`、`/flow deliver`、`/flow close` 三个幂等命令串联设计（`prd-to-design`）、编码交付（`orchestrator`）、用例/上线文档、L1/L2 验收、测试环境部署插槽与上线归档；仅 `/flow` 写台账，下游技能保持 100% 独立无耦合。
argument-hint: "new <PRD链接或主题> [deliverable_id] | deliver <deliverable_id> | close <deliverable_id> | status"
metadata:
  author: zsy
  version: '2.0.0'
---

# 需求全生命周期门面（`flow`）

定位为**无状态生命周期门面**，而非大一统编排器。读本地配置 `${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（回退 `~/.config/agent-req/feishu.json`；Schema、列定义、`lark-cli` 约定与适配器见 [`references/delivery-contract.md`](references/delivery-contract.md)）。

## 硬不变量（反单体、单一事实源）

1. **台账唯一写者**：仅 `/flow` 读写飞书台账；所有下游技能（`prd-to-design`、`orchestrator`、`review-loop`、`gen-test-case` 及上线文档 / L1 / L2 / 发布观测技能）保持 **100% 独立可单跑、零台账钩子**。
2. **每类事实唯一 SSOT**：飞书 = 需求索引与面向人文档；Git = 代码/分支/SHA；Surefire/JSONL = 测试结果；实时发布校验 = 测试环境运行镜像；观测系统 = 线上观测。**严禁**把细粒度编码批次状态或会话 ID 镜像进飞书。
3. **无状态脚本封装 `lark-cli` 细节与幂等写入**：Base/Wiki 读写走 `python3 ~/.agents/skills/flow/scripts/flow_feishu.py`（封装 `--as user --json`、URL 剥壳、单选数组、按 `--repo` 局部合并 `targets`/隔离 `blocker`、`提测日期` 只写一次、保护 `[上线阻塞]`、`wiki +move` 禁 `--space-id` 与 `1254291` 重试，零流程逻辑），交付度量同步走 `flow_metrics.py`；读文档正文直调 `lark-cli --as user`。Base **非分布式锁**（单仓单分支单主控）；先按 `deliverable_id` 查再建/复用。
4. **交付粒度 = 独立发版边界**：1 行台账 = 1 个独立发版交付单元（`deliverable_id`）；同批一起发的多仓共享 1 行，独立发版的分卷拆为多行。

---

## 命令 1：`/flow new <PRD URL or topic> [deliverable_id]`

设计窗口入口：初始化或复用需求目录与台账行，原地衔接 `prd-to-design`。

1. **读取配置与幂等定位**：读 `${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（不存在回退 `~/.config/agent-req/feishu.json`）。未传 `deliverable_id` 时从 PRD/主题生成简短稳定 ID（如 `<req_id>` 或 `<req_id>-part-a`）。先在 Base 按 `deliverable_id` 查询并在 `active_folder_node_token`（`活跃需求`）下匹配子节点：**若已存在且已离开 `DESIGN`（如 `DELIVERING`/`TESTING`/`CLOSED`），仅返回当前真实阶段与下一动作，严禁回退状态或覆盖 `blocker`**；仅明确要求重设计时重开。
2. **初始化节点、台账与 PRD 索引**：调 `flow_feishu.py init <deliverable_id> --req-id <req_id> --title "<title>" [--prd-url "<PRD_URL>"] [--meeting-url "<纪要URL>"] [--source-text "<无链接时的原始需求要点>"]`（幂等在 `活跃需求` 下建 Wiki 目录节点、写 `DESIGN` 台账行，并在主文档写入 `## 需求来源` 活链接——**禁全文复制原 PRD 防漂移**）。
3. **原地交接设计（自动串联）**：直接在当前窗口进入 `prd-to-design` 并显式开启**自动串联**（前置条件达成即自动触发 `grilling`、`design-doc-impl` 与 `design-doc-spec`，不再停等手敲命令；**业务澄清回答、Phase 2 架构拍板与最终封板确认仍归用户**；用户确认 `《拍板总账》` 并授权后，调 `flow_feishu.py sync-decisions <deliverable_id> --doc "<PRD_URL>" --file /tmp/p2d-<id>/decisions.md --fallback-doc "<workspace_url>"` 幂等回填原 PRD 末章，只读时退回主文档并提醒）。
4. **封板落账与可选自动开交付窗**：用户确认设计封板后，核验 `技术实施方案`（及可选 `技术评审稿`）位于 `workspace_url` 下，读取当前 `revision_id`，调 `flow_feishu.py patch <deliverable_id> --impl-ref "<impl_url> @rev:<revision_id>" --status READY --clear-exec-blocker`，并输出交接指令：
   ```text
   /flow deliver <deliverable_id>
   ```
   若明确要求「封板并开窗交付」，调 `python3 ~/.agents/skills/flow/scripts/handoff_window.py <deliverable_id> --title "<需求短名>"`（自动创建 `flow-<需求短名>`、继承项目、锁模型且幂等防重；仅说「封板」时不擅开写，返回非 0 时退回手动指令）。

---

## 命令 2：`/flow deliver <deliverable_id>`

交付窗口入口（**幂等对账续跑**，不设 `/flow resume`）：每次先与外部真相对账，再沿前置条件推进至提测绿灯或命中 4 类停机条件。

### 2.1 启动对账与版本安全门禁

1. 读配置与 Base 行（核验行存在、`impl_ref` 非空；若已是 `CLOSED`/`CANCELLED`/历史态 `RELEASED` 则停止确认，禁回退 `DELIVERING`）。
2. **外部真相对账与 `TESTING` 增量热修快车道**：按 `(deliverable_id, repo)` 解析 `<orch_dir>`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`），多仓测试产物按 repo 隔离；批量并发体检可直接跑 0-Token `flow_feishu.py status [--check-rev]`。核对仓库、分支、Git 祖先关系、worktree/`HEAD`/远端 push、**最新有效**测试产物（同范围有更新失败时旧 `PASS` 失效）及 `preflight_cmd`：
   - 若台账已是 `TESTING` 且最新有效证据、`verified_code_sha` 与部署镜像全部对齐当前 `HEAD` → 直接短路并**保留原 `提测日期`**；
   - **提测打回热修快车道（Delta Re-verify）**：若台账已是 `TESTING`（存在历史 `verified_code_sha`）且当前 `HEAD` 是原 `verified_code_sha` 的新后代（`fix:` 热修增量）→ 免重跑完整 `orchestrator` 拆批，直接对 `verified_code_sha..HEAD` 做增量门禁核查（跨模块/高风险调 `review-loop --base <verified_code_sha> --committed-only`）并写 `patch --repo <repo> --feature-sha <head> --verified-sha "" --deploy-sha ""` → 按增量影响面跑受影响 L1（新增回归点追加 `TC-*` 并同步刷新飞书用例与非易失 `matrix.baseline.md`）写 `--verified-sha <head>` → 跑棒 C（`deploy_test` + 受影响 L2 + `matrix-report --require-pass`）后落回 `TESTING`（保留首次 `提测日期`）。
3. **实施稿修订安全门禁（防静默按未审版本编码）**：用 `lark-cli docs +fetch` 拉最新 `技术实施方案` 比对 `revision_id` 与 Base `impl_ref`（多卷逐份核对）：
   - 一致 → 继续；有新 `revision_id` → 做语义 diff：仅措辞/排版微调则静默更新 `impl_ref` 继续；涉外部契约、DB/索引、不变量或分期变更，立即停机待确认后再更新 `impl_ref`。
4. 更新 Base：`flow_feishu.py patch <deliverable_id> --status DELIVERING [--repo <repo>] --clear-exec-blocker`（自动保留其他仓阻塞与未解除 `[上线阻塞]`）。

### 2.2 串行多 AGY 自适应接力交付（极薄外层主控）

适配器优先取 `feishu.json` `adapters`，缺省回退本地快捷路由。`/flow deliver` 充当极薄外层控制器（拉起子会话统一带 `FLOW_DELIVERABLE_ID=<deliverable_id>` 无感归集进程树遥测），自适应拆批与安全边界换窗交 `orchestrator` 决策（编码接力棒默认用 `run_agy.sh --model gemini-4-carbon-high --mode accept-edits` 做强主控、其下 `coder`/`fixer` 保持默认 `gemini-4-neon-high`；清晰任务单窗跑完，仅在安全边界换窗时串行拉新窗，见 `references/delivery-contract.md`）：

1. **分支与基线就绪**：确保干净特性分支/worktree 就绪，核验仓库、分支、`impl_ref` 与 Git 祖先关系，用 `flow_feishu.py patch <deliverable_id> --repo <repo> --branch <branch> --feature-sha <sha>` 按仓局部合并 `targets`（区分 `feature`/`verified`/`deploy` 三 SHA，免手拼整列互踩）。**不把 `baseline.md` 全卷复制进 `<orch_dir>`**（仅冻结 `impl.md`；`baseline.md` 与 `pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需检索，缺失时按需重核不重跑设计）。
2. **编码接力循环（`orchestrator` 自适应换窗）**：显式传 `<orch_dir>`、本次 `relay_id`、冻结 `impl.md`（**阻塞编码未决项 == 0** 且范围清晰时免 Plan 确认）及恢复理由/拍板（**由 `orchestrator` 独占更新 `STATE.md`**，外层不直写检查点）。**`/flow` 托管时，通知 `orchestrator` 保留全量构测、整 diff 终审决策权留给收尾交付**。每次干净退出时保留最近一次未触发换窗压力的 `orchestrator` `conversation_id`（位于 `<orch_dir>/relays/*/meta.json`），供棒 C 发现服务端 Bug 时优先热续接回原 `orchestrator` 裁决修复。恢复时区分 `STATE.md` 编码完成 SHA 与 `feature_sha`：相等则短路跳过编码；前者是后者祖先时核对增量是否属已确认收尾变更，禁盲目重跑编码。每次 `run_agy.sh` 返回后**严格按序路由**：
   - ① 先跑 `python3 ~/.agents/skills/flow/scripts/check_relay.py --meta <meta.json> --state <orch_dir>/STATE.md --relay-id <relay_id> --repo <repo> --prev-head <prev_head>` 核对布尔事实（`wrapper_ok`、`stale_continue`、`safe_to_trust_state`、`head_advanced`、`dirty_files_count`），并确认无存活旧写入者（`worktree.sh list` 不能单独证明退出；无法确认时停机）；
   - ② 瞬态失败在可安全重放且现场干净后做有限重试；配额耗尽或其他非瞬态 `exit != 0` 立即 `BLOCKED` 停机（**严禁**落入过期 `CONTINUE`；新写 `FUSE`/`BLOCKED` 正常停机）；
   - ③ 仅当 `STATE.md` 存在、`checkpoint: FINAL` 匹配当前 `relay_id` 且有实质进展时才接受 `CONTINUE`（拉新窗）或 `DONE`（进收尾）；无新增信息且重复动作即 `BLOCKED`；
   - ④ 命中 `FUSE | BLOCKED` 调 `patch <deliverable_id> [--repo <repo>] --blocker-exec "..."`（可选 `dev-flywheel notify-event`）停机交用户。
3. **分棒收尾交付（Staged Delivery Tail，独立于编码 `DONE`，外层按棒调度防单窗过载，每棒按外部证据幂等短路）**：
   - **棒 A｜整 diff 终审门禁（按需独立编码棒，单点归属 `/flow`）**：
     - 改动大/跨模块耦合高、含未批审增量、高风险变更未终审或用户显式要求 → 独立拉起 `run_agy.sh --mode accept-edits` 调 `adapters.review_loop_skill`（**显式传交付基准 `start_sha`** 与 `--committed-only` 防先合 `master` 空 diff 假 `PASS`；范围变化换新 `--out-dir`）。命中 `FUSE`/`BLOCKED` 停机落账；若 `PASS` 且 `code_changed == true`，**重跑构测与质量门禁 + commit/push + `patch --repo <repo> --feature-sha <sha> --verified-sha "" --deploy-sha ""`** 后退出回收上下文；
     - 已逐批独立验收且跨批语义全覆盖（或仅改 `src/test/**`）→ 仅核验质量门禁与已 push `feature_sha`。
   - **棒 B｜文档/用例并发 + L1 本地集成验证**：
     - 先调 `flow_feishu.py find-child <workspace_url> "<title>"` 查子节点（存在则复用；若本地 `matrix.md` 缺失但飞书用例文档已存在，先 `docs +fetch` 回拉还原），并发派发 `adapters.release_doc_skill` 与 `adapters.qa_cases_skill`（默认 `gen-test-case`，固定 `--skip-java-hook`，首次校验通过按 `delivery-contract.md` §5 固化非易失 `matrix.baseline.md`；`release-doc` 实证阻塞上线项时置顶汇报并以 `--add-release-blocker` 落账）；
     - 基于 `context-pack.md`（若配 `adapters.context_pack_cmd` 先生成）与 `matrix.md` 在干净工作区/隔离 worktree 跑 `adapters.l1_skill`；若缺口补齐改了测试代码，**重跑检查 + commit/push 刷 `--feature-sha <sha> --verified-sha "" --deploy-sha ""` 并重跑 0-Token `context-pack`**；通过后写 `patch --repo <repo> --verified-sha <sha>`。
   - **棒 C｜测试前置、自动部署、L2 终验与有界修复闭环**（按 [`references/delivery-contract.md`](references/delivery-contract.md) §4 幂等推进，已过步骤按外部证据短路）：
     1. **C1｜Test Prep（执行《上线文档（test）》发版前项）**：若存在发版前可执行项，派 `/gpt`（固定 `--skip-java-hook`，硬锁 `env=test`）先只读核对现状并幂等跳过已存在项，自动执行 `test` Nacos 新增/修改（如关态预置）及 `test` Mongo/MySQL 建索引与幂等 DML；遇删库/删表/删索引、生产风险或无权限外部控制台（如 Shenyu）立即停机落账。
     2. **C2｜Merge & Wait Rollout（`glab-mr` 自动部署与滚动等待）**：调 `adapters.deploy_test_cmd submit --provider glab-mr`（合并前自动快照各目标服务 VMP 旧镜像 tag、推特性分支至 `gitlab` remote、创建/复用并自动合入 `feature -> test` MR 触发 Jenkins 自动构建，**严禁将 `test` 反向合回特性分支**）；再调 `wait-rollout --submission-id <id> --out <rollout.json>` 轮询 VMP/TLS 直到全部目标服务切换到新 tag、旧 Pod 全退、全 Ready 且启动日志命中，落盘兼容 `verdict` 的 `rollout.json` 并刷 `patch --repo <repo> --deploy-sha <deploy_sha>`。`glab` 鉴权失效（401）、MR 合并冲突或滚动超时立即 `BLOCKED` 停机，不消耗修复配额。
     3. **C3｜Post-Deploy（按需发布后配置生效）**：若《上线文档（test）》含旧副本全退后的开关热更（如 `enabled: true`），在 `wait-rollout` 通过后派 `/gpt`（`--skip-java-hook`）热更并回读校验。
     4. **C4｜L2 黑盒终验与门禁**：跑 0-Token `adapters.preflight_cmd` → 派 `/gpt`（`--skip-java-hook`）跑 `adapters.l2_skill` → 调测试终审门禁 `verdict`（必传 `--deploy-state <rollout.json>`、`--leak-scan`、有非易失 `matrix.baseline.md` 时必传 `--baseline-matrix`）与 §4 放行判据；退出码 `0` 即进入第 4 步提测落账。
     5. **C5｜L2 失败三路回流闭环（最多 2 轮防死循环）**：仅 L2 脚本/测试数据问题在 L2 内自修重跑；疑似服务端代码 Bug 时，优先热续接上一次干净完成的 `orchestrator` 会话（`FLOW_STAGE="l2-fix"`，`run_agy.sh --conversation <last_orch_id> --mode accept-edits`；无可用会话或触发换窗压力时在同 `<orch_dir>` 新起 `run_agy.sh --model gemini-4-carbon-high --mode accept-edits` 接力），喂入 `verdict.json`、`l2-verify-report.md` 与失败 `TC-*` 由 `orchestrator` 做三路裁决：
        - **真服务端 Bug**：`orchestrator` 走隔离 worktree `/agy` 修复 → 独立 `/gpt` 复审 → `worktree.sh land` → L0 构测与受影响 L1 回归 → commit/push；外层刷新 `--feature-sha <sha> --verified-sha <sha> --deploy-sha ""` 后自动回到 **C2** 重合 `gitlab/test`、等新 rollout 并复验 L2（外层 `L2 → orchestrator` 闭环上限 **2 轮**，超限即 `FUSE` 停机；免重跑全量 `review-loop`）；
        - **`NO_CODE_CHANGE`**（裁决为脚本/环境/脏数据误报）：不改代码不重部署，带回证据退回 C4 修正 L2 脚本后重跑；
        - **`FUSE`**（触及已封板契约/范围冲突）：立即停机落账交人工拍板。
4. **提测落账与旁路度量**：**仅在**测试环境部署核验且最新 `matrix-report --require-pass` 全 PASS 后，调 `flow_feishu.py patch <deliverable_id> --status TESTING [--repo <repo> --deploy-sha <sha>] --set-test-date YYYY-MM-DD --clear-exec-blocker`（保持 `提测日期` 只写一次并保留未解 `[上线阻塞]`）；随后旁路执行 `flow_metrics.py sync <deliverable_id> --stage TESTING --best-effort`（热修加 `--inc-hotfix`，失败仅告警**禁回退或阻塞主交付**）。重跑 L2 变化后须同步刷新 `targets` + `blocker` + 状态（禁半写）。

### 2.3 四类精确停机条件

命中任一条件立即停止自动推进，以 `--blocker-exec`（多仓带 `--repo <repo>`）将 **`[类型] 具体原因｜下一步动作`** 写入 Base `blocker`（不覆盖其他仓阻塞与未解除 `[上线阻塞]`）并汇报（解决后重跑 `/flow deliver <deliverable_id>` 幂等续跑）：

| 类型 | 触发条件 | 处置纪律 |
|---|---|---|
| **1. 决策熔断｜契约/范围冲突** | 需修改已封板 `impl` 的外部契约、DB Schema、业务规则或分期拆分 | 停止编码/修复，呈交冲突点等用户拍板并同步更新 `impl_ref` |
| **2. 决策熔断｜修复不收敛** | 编码/终审执行器判定修复不收敛（预算归属各自技能） | 保留现场与报告路径，交用户裁决 |
| **3. 决策熔断｜高危/生产变更** | 任何**未授权的 `prod` 变更**；`test` 环境高危不可逆操作（删库/删表/删索引/全量清数据）或无自动化权限的外部控制台/移动端 UI 操作（已核准《上线文档（test）》内的 `test` Nacos 增改、建索引与幂等 DML 默认自动放行） | 严禁越权代执行，列明精确人工步骤 |
| **4. 执行阻塞（`BLOCKED`）** | 缺鉴权/Scope（含 `glab` 401）、`test` MR 合并冲突、测试环境未部署或滚动超时、共享测试账号被占、关键用例 `BLOCKED` | 干净暂停/跳过，**绝不消耗代码修复配额**，也不伪装成架构决策 |

---

## 命令 3：`/flow close <deliverable_id>`

上线确认与归档收口：

1. **人工确认上线与观测事实**：向用户核实生产已上线、准确上线日期及线上观测结论（默认 `GREEN`、`0` 缺陷；**严禁**凭分支合并或测试通过自动推断生产发布）。
2. **幂等更新、旁路度量与归档**：分别核验 Base 上线日期与 Wiki 父目录，仅补缺失动作——未写时调 `flow_feishu.py patch <deliverable_id> --status CLOSED --set-release-date YYYY-MM-DD`（无未解上线阻塞时加 `--clear-release-blocker`）；旁路调 `flow_metrics.py sync <deliverable_id> --stage CLOSED --prod-verdict <GREEN|YELLOW|RED> --prod-defects <N> --best-effort`（非阻塞）；节点未归档时调 `flow_feishu.py archive <deliverable_id>`（按 `archive_month_format` 移入 `YYYYMM`）。
3. **明确不做的两件事**：
   - **不强删**本地 Git worktree（交 `worktree.sh land` 或人工清理，防误删未推送改动）；
   - **不自动关**生产发布观测（`adapters.release_watch_skill` 按自身周期独立结项）。
