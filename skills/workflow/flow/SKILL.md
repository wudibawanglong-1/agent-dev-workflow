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

1. **台账唯一写者**：只有 `/flow` 读写飞书多维表格台账；所有下游技能（`prd-to-design`、`orchestrator`、`gen-test-case` 及本地配置的上线文档 / L1 / L2 / 发布观测技能）保持 **100% 独立可单跑、零台账钩子**。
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
2. **外部真相对账**：核对 Git 分支/worktree/`HEAD`/远端 push 状态、现有测试目录产物（`<test_dir_root>/<deliverable_id>/`，`test_dir_root` 默认 `/tmp/flow-test` 或取自配置 `adapters.test_dir_root`），以及 `preflight_cmd` 可用性，跳过已满足且 SHA 一致的步骤。
3. **实施稿修订安全门禁（防静默按未审版本编码）**：通过 `lark-cli docs +fetch` 拉取最新 `技术实施方案` 并比对 `revision_id` 与 Base `impl_ref`：
   - 修订号一致 → 直接继续；
   - 存在更新的 `revision_id` → 做语义 diff：仅措辞/排版微调则静默更新 `impl_ref` 后继续；若涉及外部契约、DB/索引、业务不变量或分期边界变更，立即停机交用户确认后再更新 `impl_ref`。
4. 更新 Base：`status=["DELIVERING"]`、`blocker=null`。

### 2.2 串行多 AGY 切片接力交付（极薄外层主控，0 上下文压缩）

适配器命令与技能优先取 `feishu.json` 的 `adapters` 字段，缺失时回退到本地工作区/全局规则的快捷路由。`/flow deliver` 充当**极薄外层接力控制器**（3~6 小时长任务零上下文压缩）：**小需求（`≤2` 批/极小范围）可在单切片内直接完成**；**中大型需求（`>2` 批）串行循环拉起全新 `run_agy.sh --mode accept-edits` 切片**（每片 0% 历史包袱，启动即读 Base/冻结 `impl.md` + `/tmp/orch-<id>/STATE.md` + `git status`，调用模板见 `references/delivery-contract.md`）：

1. **分支与工作区就绪**：确保干净特性分支/worktree 已就绪；新创建或变更目标仓/分支时回写 Base `targets`（如 `<repo>@<branch>`）。
2. **编码切片循环（`Slice 1..K`，`orchestrator` 切片模式）**：每切片预算 `≤2` 波次或 `≤4` 批次（封板 `impl.md` 满足 `未决项 == 0` 且范围清晰时免机械 Plan 确认），读取返回的 `HANDOFF` 块与 `run_agy.sh` 退出态路由：
   - `HANDOFF_STATUS: CONTINUE` → 立即拉起下一全新 `run_agy.sh` 切片继续推进；
   - `failure_kind=network|timeout` → 基于 `STATE.md` + Git 事实原地重跑同一干净切片（最多 **2 次**瞬态重试）；
   - `HANDOFF_STATUS: FUSE | BLOCKED` → 立即停机，写 `blocker` 到飞书 Base（可选调 `dev-flywheel notify-event`），把精确问题呈交用户；用户回复后记录决策再拉起下一切片；
   - `HANDOFF_STATUS: DONE` → 进入收尾交付切片。
3. **收尾交付切片（`Slice K+1`，全新 `run_agy.sh`）**：串行推进交付闭环：
   - **整 diff 只读复审与质量门禁**：对特性分支整 diff 执行只读验收与仓内质量门禁，确认已 push。
   - **上线文档 + 测试用例并行生成**：并行派发 `adapters.release_doc_skill`（写至 `workspace_url` 下）与 `adapters.qa_cases_skill`（默认 `gen-test-case`，飞书用例写至 `workspace_url` 下，纯数字 `TC-<digits>` 矩阵落盘 `<test_dir_root>/<deliverable_id>/matrix.md`）。
   - **L1 本地集成测试 + 可选缺口补齐**：使用 `<test_dir_root>/<deliverable_id>/context-pack.md`（若配置 `adapters.context_pack_cmd` 则先生成）与 `matrix.md` 在独立 worktree/干净工作区执行 `adapters.l1_skill`；若 `matrix.md` 存在未映射 L1 用例行，按需做一次定向补齐（详见 `references/delivery-contract.md`）。
   - **可插拔 `deploy_test` 与 L2 黑盒验证**：若配置 `adapters.deploy_test_cmd` 则按序执行 `submit`（硬锁 `test` + 白名单，禁碰 `prod`）→ `status` → `verify-rollout`（实查测试环境运行镜像/SHA）；未配置或需人工触发则按 `BLOCKED` 停机。L2 先跑 0-Token `adapters.preflight_cmd`，通过后再跑 `adapters.l2_skill`；**仅当同时满足** `adapters.matrix_report_cmd --require-pass` 通过、`UNKNOWN == 0`、实测已部署 SHA 与 `targets` 一致时认定 PASS。
4. **提测落账**：**仅在**测试环境 `verify-rollout` 通过且必跑验证全部 PASS 后，写回 Base：`status=["TESTING"]`、`提测日期=<当日日期>`、`blocker=null`（绝不把 git push、L1 通过或提单动作误记为提测）。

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
