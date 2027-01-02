---
name: flow
description: 需求全生命周期极薄元控门面（轻 harness、重模型）：围绕飞书多维表格粗粒度台账与个人知识库目录，以 `/flow new`、`/flow deliver`、`/flow close` 三个幂等命令串联设计（`prd-to-design`）、编码交付（`orchestrator`）、用例/上线文档、本地与目标环境验收及上线归档；按仓能力配置自适应多技术栈，仅 `/flow` 写台账，下游技能保持 100% 独立无耦合。
argument-hint: "new <PRD链接或主题> [deliverable_id] | deliver <deliverable_id> | close <deliverable_id> | status"
metadata:
  author: zsy
  version: '2.1.0'
---

# 需求全生命周期门面（`flow`）

定位为**无状态生命周期门面**，而非大一统编排器。读本地配置 `${FLOW_CONFIG:-~/.config/agent-flow/feishu.json}`（回退 `~/.config/agent-req/feishu.json`；Schema、3 级仓能力解析、`lark-cli` 约定与按需栈手册索引见 [`references/delivery-contract.md`](references/delivery-contract.md)）。无需台账的小需求仍直调 `orchestrator`。

## 硬不变量（反单体、单一事实源）

1. **台账唯一写者**：仅 `/flow` 读写飞书台账；所有下游技能（`prd-to-design`、`orchestrator`、`review-loop`、`gen-test-case` 及文档/验证/发布观测技能）保持 **100% 独立可单跑、零台账钩子**。
2. **每类事实唯一 SSOT**：飞书 = 需求索引与面向人文档；Git = 代码/分支/SHA；构测/门禁产物 = 测试结果；实时部署/产物核验 = 目标就绪状态；观测系统 = 线上观测。**严禁**把细粒度编码批次状态或会话 ID 镜像进飞书。
3. **无状态脚本封装细节与 3 级仓能力**：Base/Wiki 读写走 `python3 ~/.agents/skills/flow/scripts/flow_feishu.py`（封装 `--as user --json`、URL 剥壳、单选数组、按 `--repo` 局部合并 `targets`/隔离 `blocker`、`提测日期` 只写一次、保护 `[上线阻塞]`、`wiki +move` 禁 `--space-id` 与 `1254291` 重试，零流程逻辑）；仓能力与栈手册按 3 级优先级（`<repo>/.agent-flow.json > feishu.json repo_profiles > 全局 adapters`）走 `flow_profile.py resolve --repo <repo> --json`（缺省与既有全局配置 **100% 兼容**，仅对命中技术栈按需加载 `references/profiles/<name>.md` 防上下文污染）；度量走 `flow_metrics.py`；读文档直调 `lark-cli --as user`。Base **非分布式锁**（单仓单分支单主控）；先按 `deliverable_id` 查再建/复用。
4. **交付粒度 = 独立发版边界**：1 行台账 = 1 个独立发版交付单元（`deliverable_id`）；同批一起发的多仓/全栈共享 1 行，独立发版的分卷拆为多行。

---

## 命令 1：`/flow new <PRD URL or topic> [deliverable_id]`

设计窗口入口：初始化或复用需求目录与台账行，原地衔接 `prd-to-design`。

1. **读取配置与幂等定位**：读本地 `feishu.json`。未传 `deliverable_id` 时从 PRD/主题生成简短稳定 ID（如 `<req_id>` 或 `<req_id>-part-a`）。先在 Base 按 `deliverable_id` 查询并在 `active_folder_node_token`（`活跃需求`）下匹配子节点：**若已存在且已离开 `DESIGN`（如 `DELIVERING`/`TESTING`/`CLOSED`），仅返回当前真实阶段与下一动作，严禁回退状态或覆盖 `blocker`**；仅明确要求重设计时重开。
2. **初始化节点、台账与 PRD 索引**：调 `flow_feishu.py init <deliverable_id> --req-id <req_id> --title "<title>" [--prd-url "<PRD_URL>"] [--meeting-url "<纪要URL>"] [--source-text "<无链接时的原始需求要点>"]`（幂等在 `活跃需求` 下建 Wiki 目录节点、写 `DESIGN` 台账行，并在主文档写入 `## 需求来源` 活链接——**禁全文复制原 PRD 防漂移**）。
3. **原地交接设计（自动串联）**：直接在当前窗口进入 `prd-to-design` 并显式开启**自动串联**（前置条件达成即自动触发 `grilling`、`design-doc-impl` 与 `design-doc-spec`；**业务澄清回答、Phase 2 架构拍板与最终封板确认仍归用户**；用户确认 `《拍板总账》` 并授权后，调 `flow_feishu.py sync-decisions <deliverable_id> --doc "<PRD_URL>" --file /tmp/p2d-<id>/decisions.md --fallback-doc "<workspace_url>"` 幂等回填原 PRD 末章，只读时退回主文档并提醒）。**未在仓配置中显式禁能的能力默认严格按完整标准门禁执行，严禁静默降级**。
4. **封板落账与可选自动开交付窗**：用户确认设计封板后，核验 `技术实施方案`（及可选 `技术评审稿`）位于 `workspace_url` 下，读取当前 `revision_id`，调 `flow_feishu.py patch <deliverable_id> --impl-ref "<impl_url> @rev:<revision_id>" --status READY --clear-exec-blocker`，并输出交接指令：
   ```text
   /flow deliver <deliverable_id>
   ```
   若明确要求「封板并开窗交付」，调 `python3 ~/.agents/skills/flow/scripts/handoff_window.py <deliverable_id> --title "<需求短名>"`（自动创建 `flow-<需求短名>`、继承项目、锁模型且幂等防重；仅说「封板」时不擅开窗，返回非 0 时退回手动指令）。

---

## 命令 2：`/flow deliver <deliverable_id>`

交付窗口入口（**幂等对账续跑**，不设 `/flow resume`）：每次先与外部真相对账，再沿前置条件推进至提测/验收绿灯或命中 4 类停机条件。

### 2.1 启动对账、仓能力解析与版本安全门禁

1. 读配置与 Base 行（核验行存在、`impl_ref` 非空；若已是 `CLOSED`/`CANCELLED`/历史态 `RELEASED` 则停止确认，禁回退 `DELIVERING`）；对每个目标仓运行 `flow_profile.py resolve --repo <repo> --json` 解析 `stack`、`profile_doc`、`worktree_strategy`、`build_check`、`test_paths`、`human_gates`、`delivery_exit` 与合并后 `adapters`（按 `profile_doc` 按需读取 `references/profiles/<name>.md`，含零配置 Java 仓自动识别 `java-microservice.md`）。
2. **外部真相对账与 `TESTING` 增量热修快车道**：按 `(deliverable_id, repo)` 解析 `<orch_dir>`（单仓 `/tmp/orch-<deliverable_id>/`，多仓 `/tmp/orch-<deliverable_id>-<repo>/`），多仓测试产物按 repo 隔离；批量并发体检可直接跑 0-Token `flow_feishu.py status [--check-rev]`。核对仓库、分支、Git 祖先关系、worktree/`HEAD`/远端 push、**最新有效**验证产物（同范围有更新失败时旧 `PASS` 失效）及 `preflight_cmd`：
   - 若台账已是 `TESTING` 且最新有效证据、`verified_code_sha == HEAD` 且存在关联当前 `verified_code_sha` 的有效 `deploy` 锚点（`deploy_sha` / `preview:<hash>` / `pkg:<hash>` / `na`）→ 直接短路并**保留原 `提测日期`**；
   - **提测打回热修快车道（Delta Re-verify）**：若台账已是 `TESTING`（存在历史 `verified_code_sha`）且当前 `HEAD` 是其新后代（`fix:` 热修增量）→ 免重跑完整 `orchestrator` 拆批，直接对 `verified_code_sha..HEAD` 做增量门禁核查（跨模块/高风险调 `review-loop --base <verified_code_sha> --committed-only`）并写 `patch --repo <repo> --feature-sha <head> --verified-sha "" --deploy-sha ""` → 跑受影响本地验证（新增回归点追加 `TC-*` 并同步刷新飞书用例与非易失 `matrix.baseline.md`）写 `--verified-sha <head>` → 跑阶段 C 后落回 `TESTING`（保留首次 `提测日期`）。
3. **实施稿修订安全门禁（防静默按未审版本编码）**：用 `lark-cli docs +fetch` 拉最新 `技术实施方案` 比对 `revision_id` 与 Base `impl_ref`（多卷逐份核对）：一致 → 继续；有新 `revision_id` → 语义 diff：仅措辞/排版微调则静默更新 `impl_ref` 继续；涉外部契约、数据 Schema/索引、不变量或分期变更，立即停机待确认后再更新 `impl_ref`。
4. 更新 Base：`flow_feishu.py patch <deliverable_id> --status DELIVERING [--repo <repo>] --clear-exec-blocker`（自动保留其他仓阻塞与未解除 `[上线阻塞]`）。

### 2.2 串行多 AGY 自适应接力交付（极薄外层主控）

适配器取 `flow_profile.py resolve` 结果，缺省回退全局 `feishu.json` `adapters`（调用非源码修改子会话统一传 `--skip-repo-hook`，兼容旧别名 `--skip-java-hook`）。`/flow deliver` 充当极薄外层控制器（拉起子会话统一带 `FLOW_DELIVERABLE_ID=<deliverable_id>` 归集遥测），自适应拆批与安全边界换窗交 `orchestrator` 决策（编码接力默认 `run_agy.sh --model gemini-4-carbon-high --mode accept-edits`、其下 `coder`/`fixer` 默认 `gemini-4-neon-high`，详见 `references/delivery-contract.md`）：

1. **分支与基线就绪**：确保干净特性分支/worktree（按 `worktree_strategy` 处理重构建仓），核验仓库、分支、`impl_ref` 与 Git 祖先关系，调 `flow_feishu.py patch <deliverable_id> --repo <repo> --branch <branch> --feature-sha <sha>` 局部合并 `targets`（区分 `feature`/`verified`/`deploy` 三锚点）。**不把 `baseline.md` 全卷复制进 `<orch_dir>`**（仅冻结 `impl.md`；`baseline.md`/`pre-impl-hazards.md` 留 `/tmp/p2d-*/` 按需检索）。
2. **编码接力循环（`orchestrator` 自适应换窗）**：显式传 `<orch_dir>`、`relay_id`、冻结 `impl.md`（**阻塞编码未决项 == 0** 且范围清晰时免 Plan 确认）及恢复理由/拍板（**`orchestrator` 独占更新 `STATE.md`**，全量构测留其内跑、整 diff 终审留给阶段 A）。干净退出时记录最近未触发换窗压力的 `orchestrator` `conversation_id`（`<orch_dir>/relays/*/meta.json`）供阶段 C 发现代码 Bug 时优先热续接。恢复时比对 `STATE.md` 编码完成 SHA 与 `feature_sha`（相等短路，祖先核增量禁盲重跑）。每次 `run_agy.sh` 返回后**严格按序路由**：
   - ① 跑 `check_relay.py --meta <meta.json> --state <orch_dir>/STATE.md --relay-id <relay_id> --repo <repo> --prev-head <prev_head>` 核对客观布尔状态，并确认无存活旧写入者（无法确认即停机）；
   - ② 瞬态失败在现场干净且可安全重放时有限重试；配额耗尽或非瞬态 `exit != 0` 立即 `BLOCKED` 停机（**严禁**误信旧 `CONTINUE`；新写 `FUSE`/`BLOCKED` 正常停机）；
   - ③ 仅 `STATE.md` 存在、`checkpoint: FINAL` 匹配 `relay_id` 且有实质进展时接受 `CONTINUE`（拉新窗）或 `DONE`（进收尾）；无新信息重复动作即 `BLOCKED`；
   - ④ 命中 `FUSE | BLOCKED` 调 `patch <deliverable_id> [--repo <repo>] --blocker-exec "..."`（可选 `dev-flywheel notify-event`）停机交用户。
3. **分阶段收尾交付（Staged Delivery Tail，每阶段按外部证据幂等短路；能力显式为 `none` 时自动 `SKIPPED`）**：
   - **阶段 A｜变更质量（整 diff 终审与仓级构测门禁）**：改动大/跨模块耦合高、含未批审增量、高风险变更未终审或用户显式要求 → 独立拉起 `run_agy.sh --mode accept-edits` 调 `adapters.review_loop_skill`（**必传交付基准 `start_sha` 与 `--committed-only`** 防先合主干空 diff 假 `PASS`；范围变化换新 `--out-dir`）；若 `PASS` 且 `code_changed == true`，**重跑仓级 `build_check` / 质量门禁 + commit/push + `patch --repo <repo> --feature-sha <sha> --verified-sha "" --deploy-sha ""`** 后退出回收上下文。已逐批独立验收且全覆盖（或仅改 `test_paths` 声明的低风险测试路径）→ 仅核验 `build_check` 与已 push `feature_sha`。
   - **阶段 B｜交付就绪（文档/用例与本地深度验证解耦）**：文档/用例与本地验证独立按能力运行（`none` 自动 `SKIPPED`）。启用文档/用例时先 `find-child <workspace_url> "<title>"` 复用（本地 `matrix.md` 缺失但飞书用例存在时先 `docs +fetch` 回拉），并发派 `adapters.release_doc_skill` 与 `adapters.qa_cases_skill`（默认 `gen-test-case`，固定 `--skip-repo-hook`，首次校验通过固化非易失 `matrix.baseline.md` 防降级；实证上线阻塞以 `--add-release-blocker` 落账）。启用本地验证时基于 `context-pack.md`（若配 `context_pack_cmd`）与 `matrix.md` 跑 `adapters.l1_skill` / `build_check`；补测改码须重跑门禁 + commit/push 刷 `--feature-sha`、清空 `verified`/`deploy` 并重跑 `context-pack`；通过后写 `patch --repo <repo> --verified-sha <sha>`。
   - **阶段 C｜目标交付与验收（5 步抽象，栈细则按需读 `references/profiles/<name>.md`）**：若目标无交付与终验能力（`deploy_test_cmd` 与 `l2_skill` 均为 `none`/未配且无 `human_gates`），`delivery_exit=VERIFIED` 时整段 `SKIPPED`、`delivery_exit=TESTING` 时立即报配置 `BLOCKED`。若含人工真机/控制台签收（`human_gate` / `human_gates`），在完成 C2 产包/预览（若配）后产出绑定精确产物锚点（`pkg:<hash>` / `preview:<hash>`）的待签收清单并以 **`BLOCKED` 停机（不消耗修复配额）**；人工签收后仅对该锚点有效，重新产包须重新签收。否则按 5 步幂等推进（已过步骤按外部证据短路）：
     1. **C1 准备（可选）**：按《上线文档》在目标测试环境只读核对并幂等执行允许的前置配置/索引/数据准备（`--skip-repo-hook`）；遇不可逆删除、未授权生产变更或无权外部控制台立即停机落账。
     2. **C2 交付与就绪核验**：执行 `adapters.deploy_test_cmd`（或产包/预览发布）并核验目标就绪（服务切换新镜像单版本全 Ready、Preview URL/构建包哈希可追溯），落盘状态报告并刷 `patch --repo <repo> --deploy-sha <anchor>`（严禁将 `test` 反向合回特性分支；鉴权失效/合并冲突/超时立即 `BLOCKED` 不耗配额）。
     3. **C3 激活（可选）**：若需在旧副本全退或产物就绪后再切开关/热更配置，在 C2 通过后执行并回读校验。
     4. **C4 黑盒终验与门禁**：跑 0-Token `preflight_cmd`（若有）→ 派执行器（`--skip-repo-hook`）跑 `adapters.l2_skill` / E2E → 跑对应栈终审门禁（详见 `delivery-contract.md` §4 与栈手册）；退出码 `0` 放行。
     5. **C5 有界回流（最多 2 轮，跨续跑累计计数禁重置）**：纯脚本/测试数据问题在验证侧自修重跑；疑似代码 Bug 时优先热续接上一次干净完成的 `orchestrator`（`FLOW_STAGE="l2-fix"`，`--conversation <last_orch_id> --model gemini-4-carbon-high --out-dir "<orch_dir>/relays/<relay_id>"`；不可用则同 `<orch_dir>` 新起 `gemini-4-carbon-high` 冷接力）做三路裁决：**真代码 Bug** → 隔离 worktree 修复复审合入、跑受影响回归并 push，刷新 `--feature-sha`/`--verified-sha` 并清空 `--deploy-sha` 后回 **C2** 重发复验（上限 2 轮，超限 `FUSE`，免重跑全量 `review-loop`）；**`NO_CODE_CHANGE`** → `STATE.md` 顶层保持 `DONE` 并标注 `resolution: NO_CODE_CHANGE`（外层核实证据后传 `check_relay.py --allow-no-code-progress`），不改码不重发，退回 C4 修脚本；**`FUSE`** → 触及已封板契约/范围冲突，立即停机。
   - **跨仓 / 全栈两级交付**：同交付单元涉及多仓时，各仓按各自能力独立跑完 A/B/C；全部就绪后再跑交付级联合 E2E（契约+端到端闭环）全绿才由外层统一落账。联合 E2E 失败须先归因责任仓，按**最早失效证据原则**仅热续接/冷接力责任仓 `orchestrator` 修复，并**仅重跑/重发受影响仓**（未改仓既有 `verified`/`deploy` 证据继续有效，严禁因前端单改重发未变动后端）。
4. **交付落账与旁路度量（保持飞书 6 态零扩表，权威判据见 `delivery-contract.md` §4）**：
   - 标准远程交付（`delivery_exit=TESTING`，默认）：**仅在**目标部署核验且终审门禁全 PASS 后，调 `flow_feishu.py patch <deliverable_id> --status TESTING [--repo <repo> --deploy-sha <anchor>] --set-test-date YYYY-MM-DD --clear-exec-blocker`（`提测日期` 只写一次并保留未解 `[上线阻塞]`），随后旁路调 `flow_metrics.py sync <deliverable_id> --stage TESTING --best-effort`（热修加 `--inc-hotfix`，失败仅告警禁阻塞）。
   - 无远程测试环境目标（`delivery_exit=VERIFIED`）：阶段 A/B 及必跑产物/签收门禁全 PASS 后，仍沿用台账 `--status TESTING`（写 `--deploy-sha <pkg:<hash>|na>` 与 `--clear-exec-blocker`，**严禁传 `--set-test-date`**，不虚构 `提测日期`）并旁路同步 `flow_metrics.py sync <deliverable_id> --stage TESTING --best-effort`，保证看板流转、度量与下次 `deliver` 幂等短路闭环。重跑变化须同步刷新 `targets` + `blocker` + 状态（禁半写）。

### 2.3 四类精确停机条件

命中任一条件立即停止自动推进，以 `--blocker-exec`（多仓带 `--repo <repo>`）将 **`[类型] 具体原因｜下一步动作`** 写入 Base `blocker`（不覆盖其他仓阻塞与未解除 `[上线阻塞]`）并汇报（解决后重跑 `/flow deliver <deliverable_id>` 幂等续跑）：

| 类型 | 触发条件 | 处置纪律 |
|---|---|---|
| **1. 决策熔断｜契约/范围冲突** | 需修改已封板 `impl` 的外部契约、数据 Schema、业务规则或分期拆分 | 停止编码/修复，呈交冲突点等用户拍板并同步更新 `impl_ref` |
| **2. 决策熔断｜修复不收敛** | 编码/终审/C5 回流判定修复不收敛（预算归属各自技能/2 轮上限） | 保留现场与报告路径，交用户裁决 |
| **3. 决策熔断｜高危/生产变更** | 任何**未授权的 `prod` 变更**；测试环境不可逆破坏操作（删库/删表/删索引/清数据）或无自动化权限外部控制台（已核准《上线文档》内的幂等测试前置配置按栈手册放行） | 严禁越权代执行，列明精确人工步骤 |
| **4. 执行阻塞（`BLOCKED`）** | 缺鉴权/Scope、MR 合并冲突、目标未就绪或滚动超时、共享资源被占、关键用例 `BLOCKED`、**`human_gate` 待人工真机/控制台签收** | 干净暂停/跳过，**绝不消耗代码修复配额**，也不伪装成架构决策 |

---

## 命令 3：`/flow close <deliverable_id>`

上线确认与归档收口：

1. **人工确认上线与观测事实**：向用户核实生产已上线、准确上线日期及线上观测结论（默认 `GREEN`、`0` 缺陷；**严禁**凭分支合并或测试通过自动推断生产发布）。
2. **幂等更新、旁路度量与归档**：分别核验 Base 上线日期与 Wiki 父目录，仅补缺失动作——未写时调 `flow_feishu.py patch <deliverable_id> --status CLOSED --set-release-date YYYY-MM-DD`（无未解上线阻塞时加 `--clear-release-blocker`）；旁路调 `flow_metrics.py sync <deliverable_id> --stage CLOSED --prod-verdict <GREEN|YELLOW|RED> --prod-defects <N> --best-effort`（非阻塞）；节点未归档时调 `flow_feishu.py archive <deliverable_id>`（按 `archive_month_format` 移入 `YYYYMM`）。
3. **明确不做的两件事**：**不强删**本地 Git worktree（交 `worktree.sh land` 或人工清理，防误删未推送改动）；**不自动关**生产发布观测（`adapters.release_watch_skill` 按自身周期独立结项）。
