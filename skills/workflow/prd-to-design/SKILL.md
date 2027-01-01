---
name: prd-to-design
description: "需求澄清到技术方案端到端多 Agent 编排 SOP（轻 harness、重模型）：作为 `/orchestrator` 的前半段，在只读仓库前提下串联主控、`intake`、`researcher`、`griller-gpt`、三路异构独立方案切磋（`designer-neon` / `designer-carbon` / `designer-gpt`）、`impl-writer`、`reviewer-gpt` + `reviewer-agy` 与 `spec-writer`，结合 `/tmp/p2d-<id>/` 冻结文件总线与轻/标准/重型分卷机制，端到端交付第一性原理、纯契约可编码 SSOT 与下游评审稿。用户丢入 PRD、会议纪要并希望系统澄清需求边界、产出高质量实施方案与评审稿时使用。"
argument-hint: "[PRD链接/文档] [会议纪要/逐字稿] [目标分支/备注]"
metadata:
  author: zsy
  version: '3.0.0'
---

# PRD 到技术方案端到端 SOP（`prd-to-design`）

定位为 `/orchestrator` 的**前半段孪生协议**：全程**只读仓库与线上、不开 worktree、不改代码**，100% 独立（无外部台账耦合）。本文件只管阶段流转、分工、冻结总线、熔断与闸门；细则归属下游 Skill（`grilling`、`codebase-design`、`design-doc-impl`、`design-doc-spec`）。

## 角色与生命周期

| 角色 | 默认执行器 | 核心职责与生命周期 |
|---|---|---|
| **主控** | 当前会话 | 串联阶段、澄清拍板、ROI/熔断裁决、维护 `/tmp/p2d-<id>/STATE.md` 与 `@worker` 路由（不亲读大段原文/PNG） |
| **`intake`（按需）** | Swarm 干净 worker（`gemini-4-neon-high`）/ 子 Agent | 长 PRD/多文档摸底落 `prd-digest.md`（保留删除线与变更口径），回精炼摘要与产物路径，**用完即 `kill`** |
| **`researcher`** | `/gpt`（直调 `run_gpt.sh`） | Phase 0 现状/量级摸底 + Phase 2→3 定向排雷 + 随叫随派；`--save-result` 直落 `baseline.md` / `pre-impl-hazards.md` |
| **`griller-gpt`** | `/gpt`（独立只读） | Phase 1 触发 `grilling` 后并行建设计树挖资金/状态/并发/存量盲区（`--save-result` 落 `grill-gpt.md`），随拍板 `--resume` |
| **`designer-neon` / `designer-carbon` / `designer-gpt`** | 3 路异构并行：`gemini-4-neon-high`（无 Swarm 走 `/agy --mode plan`）∥ `gemini-4-carbon-high`（无 Swarm 走 `/agy --model gemini-4-carbon-high --mode plan`）∥ `/gpt`（`run_gpt.sh --sandbox read-only --effort high`） | Phase 2 **同目标异构方案切磋**：共享同一第一性原理目标（不绑僵化人设），R1 独立盲出 + R2 挑战致命假设与否决过度设计（`/gpt` 用 `--save-result` 落盘）；**锁定即 `kill`，禁复用进 Phase 3/4** |
| **`impl-writer`** | Swarm **干净新开（禁 `fork`）** | Phase 3 直读冻结总线与一手源路径落 5 块纯契约 `impl.md`、自查、写飞书回读（跳过内置复核）；Phase 4 改稿（大改/熔断换干净实例），结项 `kill` |
| **`reviewer-gpt` + `reviewer-agy`** | `/gpt` 干净新开（R1/契约改动 R2 默认 `--effort high`，纯文案复核可用 `medium`/`low`）+ Swarm 干净新开（`gemini-4-carbon-high`，**禁 `fork`**；无 Swarm 走 `/agy --model gemini-4-carbon-high --mode plan`） | Phase 4 **干净异构双审**：直读冻结总线与一手源，审外部契约、DB/索引、并发/事务不变量与依赖装配（详报存 `review-*.md`），结项 `kill` |
| **`spec-writer`** | Swarm 干净新开（`gemini-4-neon-high`，**禁 `fork`**）/ 子 Agent | Phase 5 按封板 SSOT（记 `revision_id`）生成评审稿，交付后 `waiting` 供重渲，结项 `kill` |

> **四条硬红线**：
> 1. **冻结文件总线与一手源开放**：标准/重型支持 `swarm` 时，Phase 0 首步 `swarm(action="title")`（worker 一律 `workspace: "inherit"` 只读）。固定在 `/tmp/p2d-<id>/` 维护：`STATE.md`（精炼索引，锁 `<target-ref>@<commit>` 与飞书版本）、`prd-digest.md`、`baseline.md`、`decisions.md`、`architecture.md`、`pre-impl-hazards.md`（按需）；拍板或硬契约变更先刷新对应文件再派下游。**向上向主控仅回精炼执行摘要**（结论、关键风险/阻塞项与产物路径，详报/日志写盘不刷屏）；**向下游一律直传冻结总线与一手源路径**（原 PRD/纪要、`baseline.md`、`pre-impl-hazards.md` 等），让强模型按需直读原文而非依赖有损二次转述。
> 2. **异构直调与只读禁写盘**：`/gpt` 角色直走 `run_gpt.sh`；Phase 2 三方盲出交卷前**绝不贴留言板防锚定泄题**。所有 `--sandbox read-only` worker **严禁自行写盘**，统一通过 `run_gpt.sh --save-result <冻结文件路径>` 由外层脚本在成功非空时原子落盘。
> 3. **全下游隔离**：`designer-neon` 与 `designer-carbon` 锁定即 `kill`；Phase 3 `impl-writer`、Phase 4 双审与 Phase 5 `spec-writer` 一律**干净新开（禁 `fork` 脏历史）**，基于冻结总线与一手源路径独立作业。
> 4. **人工闸门与主权**：独立单跑时 Phase 1（`grilling`）、Phase 3（`design-doc-impl`）、Phase 5（`design-doc-spec`）须人工触发；**外层显式开启「自动串联」时（如 `/flow new`），前置条件达成即自动进入这 3 步（免手敲命令），但业务澄清回答、Phase 2 架构拍板与最终封板确认始终归用户**。Phase 4 落盘后一律自动触发；**改业务范围、资金底线、人工责任或架构选型的简化必交用户拍板**；短命 worker 用完即 `kill`，常驻阶段间 `waiting`，结项统一 `kill`。

## 轻重分级

- **轻量快车道**：低不可逆风险、单点影响且无复杂并发/状态/权限变更 → 不启 Swarm，跳过 `griller-gpt`、Phase 2 三方切磋与 Phase 4 双审，主控对照三门禁自检后直入 Phase 3（及按需 Phase 5）。
- **标准全流程（默认）**：跨模块/跨服务、涉资金/权限/状态机/新表/异步切流或大改老逻辑 → 单卷 Phase 0 → Phase 5。
- **重型分卷**：多独立故障域或契约面 → Phase 2 按**故障域/契约面**拆卷（隔离于 `/tmp/p2d-<id>/<part>/`），按依赖冻结；下游卷 Phase 2→4 必读前置卷 `impl.md` 并在 R1 核跨卷语义；反改共享契约须解冻前置卷定域复验，全绿方可整体封板。

## 六阶段端到端流程

每次进入新阶段在回复开头标明进度（如 `【Phase 1/5｜对齐业务全景与底线边界】`）并刷新 `STATE.md`；压缩恢复先读 `STATE.md` 对齐基准 commit 与冻结文件。

### Phase 0｜摸清现状与数据量级（只读）
1. **建盘与锁基线**：标准/重型首步 `swarm(action="title")`；核清 `HEAD` vs 目标 `origin/<target-branch>` vs 关联未上线分支，将 `<target-ref>@<commit>` 锁定至 `STATE.md` 与 `baseline.md` 首行（全程按该 commit 实核）；存在 `docs/arch-rules/INDEX.md` 时按需加载命中域规则。长 PRD/多文档派短命 `intake` 落 `prd-digest.md` 后即 `kill`。
2. **现状与定档**：派 `researcher`（`/gpt` 只读，`--save-result /tmp/p2d-<id>/baseline.md`）调研核心表/接口、调用方与线上量级，首部锁 **《真实流量与风险锚点》**（日常/峰值单量与人工兜底边界），回半页现状卡并**声明档位（轻量 / 标准 / 重型分卷）**。（*拍板后全旁路/装配/版本排雷留 Phase 2→3。*）

### Phase 1｜对齐业务全景与底线边界（`grilling`）
1. **双引擎澄清**：独立单跑等用户触发 `/grill-me`（自动串联直接进入）。后台派 `griller-gpt`（传原 PRD/`prd-digest.md` + `baseline.md`），主控当轮走 1 个具象角色 Before → After 全景并抛首轮边界题；`griller-gpt` 交卷后去重，净新增盲区标 `[GPT 补充]` 并入下轮 frontier，随拍板 `--resume`。
2. **提问纪律与冻结 `decisions.md`**：按决策依赖与认知负担分轮抛出 frontier，**单题只锁 1 个决策点**；可查事实外派 `researcher`；**纯文本输出问题与拍板单，严禁 `ask_question` 弹窗**。收敛后落盘 **`decisions.md`** 并输出精简 **《拍板总账》**（标 `[已明示]` / `[沿用默认推荐]` / `[待产品确认]`）；修正后刷新并等确认再进 Phase 2，确认后**按授权幂等回填原 PRD 末章**（固定标题 `## 需求澄清与对齐记录（<id>）`；无编辑权限则落主需求文档并提醒人工同步）。

### Phase 2｜核心架构异构切磋、反缝合收敛、拍板与定向排雷（`codebase-design` + Neon + Carbon + GPT `high`）
先退回第一性原理求最干净终态（优先 0 兼容债、不造无消费方抽象）；重型需求先定分卷边界。范围聚焦**核心架构与有真实分歧的关键主链**（不浪费在常规 CRUD/配表细节；无实质分歧或轻量快车道直接跳过三方切磋）。
1. **R1｜三路异构独立盲出（3 路并行，交卷前禁互看防锚定）**：同传冻结总线与一手源路径（原 PRD/`prd-digest.md` + `baseline.md` + `decisions.md`，按需直读原文与源码），**不分配僵化人设，三路共享同一第一性原理目标**——“在真实流量与资金/正确性底线约束下，设计最简单、最干净、零兼容债、稳固可落地的方案”——由 3 个异构模型各自盲出精简草案（禁写代码配方），让模型本身的多样性产生真实架构分叉：
   - `designer-neon`（`gemini-4-neon-high` → `draft-neon.md`）
   - `designer-carbon`（`gemini-4-carbon-high` → `draft-carbon.md`）
   - `designer-gpt`（`gpt-6.3-astra --effort high` → `draft-gpt.md`）
   每份草案先讲透**核心设计思路**：什么约束决定了如何组织与协作、为什么这样选、放弃了什么（禁把服务调用流水账当设计）；有真实变化预期时说明承接与演进时机。再列新增重资产账单、核心并发/资金不变量保障与存量处置。
2. **R2｜1 轮定点攻防（3 路并行，无实质分叉可直接跳过）**：主控将三份草案交叉发给三方（`designer-gpt` 保持 `--effort high`，可 `--resume` + `--save-result` 落 `critique-*.md`），聚焦**挑战致命假设与否决过度设计**，比较“本需求约束下哪种组织更好、什么条件下结论反转”，精简回答 3 件事（禁重写长方案、禁凑数）：
   - **致命挑战（Attack）**：指出另外两份最危险的致命假设、结构硬伤或底线破洞（附源码锚点或反例路径，无则写无）；
   - **真金吸收（Adopt）**：哪项具体设计明显优于自己、值得吸收（无则写无）；
   - **否决过度设计（Reject）**：哪些复杂建议 ROI 为负或属于过度防御缝合，坚决不该加。
3. **主控反缝合融合（严禁 2:1 投票）、拍板与三道硬门禁**：**先选定最自洽的整体架构主轴，再以最简可行基线审计每项局部加法**——无论由谁提出，仅源码实证的底线破洞或长期正 ROI 的边界收口才允许加；未收敛的取舍翻译成用户能判断的问题。完成后**立即 `kill designer-neon` 与 `designer-carbon`**，呈交 ①《架构骨架导读》（用一个具体场景讲透现状痛点、改后如何运转及为何这样设计，不看代码也能复述；调用图与排雷清单不可代替设计解释）、②《新增重资产账单》（对照最简基线）、③《关键技术决策拍板单》（仅列高迁移成本分叉；每题配 1 句人话 `示例`，按 `A（推荐）`/`B`/`C`… 写清实际收益、代价与推荐理由，禁裸抛底层黑话、不强凑二选一），并过三门禁：
   - **门禁 A（目标分支实证）**：复用能力与内部行为按锁定 commit 实核源码，禁凭方法名猜。
   - **门禁 B（风险分级与账实底线）**：守住不算错钱、不改错状态、不撕裂第三方外部账实一致；极低概率异常优先「守底线 + 告警人工兜底」。
   - **门禁 C（删检、存量处置与放大核查）**：新增资产须证既有结构不可替代，删改字段/语义须反查下游读方与告警；**存量同域处置**：主干已有同功能/同域代码时，须在 `impl.md §2` 显式写明 `权威路径 / 原地演进 / 待删旧代码`，严禁双轨叠加；**批量/同步放大**：核查批处理与同步路径基数，禁止隐藏逐项 N+1 DB/RPC 往返。
4. **冻结 `architecture.md` + 定向排雷**：拍板后落盘 `architecture.md`（同步刷新 `decisions.md` / `STATE.md`）。凡动老表/老索引、新建 App/共享依赖或关键中间件保障，进 Phase 3 前必派 `researcher`（`--save-result /tmp/p2d-<id>/pre-impl-hazards.md`）对照 `design-doc-impl/references/high-risk-checks.md` 排雷（推翻选型先回用户微调）。

### Phase 3｜SSOT 纯契约实施方案（`design-doc-impl`）
独立单跑等用户触发 `/design-doc-impl <目标文档链接>`（重型逐卷触发；自动串联在拍板与排雷后直接进入）。Swarm **干净新开 `impl-writer`（禁 `fork`）**，传冻结总线与一手源路径（原 PRD/`prd-digest.md` + `baseline.md` + `pre-impl-hazards.md` + `decisions.md` + `architecture.md`，按需直读原文），按 5 块纯契约框架落 `impl.md`（消解 `pre-impl-hazards.md`、≤25–35 KB、跳过内置复核），写飞书回读，回精炼摘要（结论、产物路径与阻塞项）并 `waiting`（阻塞编码未核实项标 `待拍板`）。

### Phase 4｜异构双审、分类路由、复杂度熔断与封板（**实施稿落盘后自动触发**）
1. **R1 异构双审（聚焦硬契约、DB 与并发不变量）**：并行派发全新 `/gpt`（`reviewer-gpt`，标准/重型默认 `--effort high`）与干净新开 `reviewer-agy`（`gemini-4-carbon-high`，禁 `fork`），均直传冻结总线与一手源路径（原 PRD/`prd-digest.md` + `baseline.md` + `pre-impl-hazards.md` + `decisions.md` + `architecture.md` + `impl.md`；分卷 B 另传 `part-a/impl.md`），首行输出 `VERDICT: PASS | NEEDS_FIX` 后自由展开实证发现（`[P0|P1] 章节/锚点 — 标题`、触发链路与最小修法，禁繁琐多括号填表）：
   - **共同聚焦**：按锁定 commit 核实源码、`pre-impl-hazards.md` 消解，紧盯**外部接口/MQ 契约、DB 表/索引与存量兼容、状态机/并发/事务/资金不变量**（每条附 `初态 → 事件序 → 错误结果 → 源码锚点`）。
   - **各自加码**：`reviewer-gpt` 加码传递依赖、自动配置、锁定版本框架语义与多步并发交错（防太松）；`reviewer-agy` 加码 `decisions.md` 覆盖、跨章可执行性推演、`docs/arch-rules/` 合规及**过紧/膨胀审计**（标出混入 `impl.md` 的代码配方、源码行号、过度加锁或可留白条款，要求删减）。
   - **风险定级**：按「违背资金/不可逆底线 → 正常/承诺重试可触发 → 检测止损与恢复能力 → 真实量级」定级；**时序步骤数 ≠ 独立异常数**，多独立极端异常叠加的理论反例标 `[低概率理论边界]` 归 P2。
2. **按问题类型路由（严禁把代码配方逼进 `impl.md`）与复杂度硬熔断**：
   - **分类路由**：
     - **外部契约 / DB 索引 / 并发与业务不变量缺陷** → 抽象翻译为契约、不变量或踩坑清单「必过结果」回写 `impl.md` 唯一章节；
     - **局部 Java 伪代码 / 私有拆法 / 变量名 / 行号修法建议** → **严禁写入 `impl.md`**（交编码阶段 `coder` 自主决定或直接丢弃）；
     - **过紧或膨胀条款** → 直接从 `impl.md` 删减留白。
   - **复杂度熔断**：若修复需**推翻已拍板责任边界、数据模型、一致性保障或核心业务假设**，或局部修补已无法自洽，**立即熔断禁 `@impl-writer` 叠补丁**——呈交降维替代方案待拍板并刷新冻结文件后改稿。
   - **按链重整**：改稿按端到端主链重整（大改或熔断时 `kill` 旧 `impl-writer` 干净新开），新添源码守卫前必 `git show <target-ref>:...` 实核，并核查重试、补偿、对账、异构通道与序列化等交叉面。
3. **防锚定复审与封板红线**：
   - **复审纪律**：凡改稿动了硬契约（表/索引、状态机、锁/事务、装配、RPC/MQ 签名或重资产），复审范围、人数与是否新开按风险定（`reviewer-gpt` 保持 `--effort high`，禁 `--resume low`），传上轮 `review-*.md` + 裁决 + diff；仅纯文案/极窄微调复核可用 `--resume` + `medium`/`low` 速核。主核闭合与无新 P0/高危 P1（漏网真 P0 仍须报，禁发散 P2）。
   - **封板红线**：`未关闭 P0/高危 P1 == 0` 且 `阻塞编码未决项 == 0` 且 `decisions.md 全覆盖` 且 `最新硬契约已复验`。反复出现新根因或迟迟不收敛时停下上报用户决断，绝不带病放行。

### Phase 5｜下游评审稿与结项清场（`design-doc-spec`）
1. **干净外派与联动**：独立单跑达封板红线后等用户触发 `/design-doc-spec <目标评审稿链接>` 或“结项”（自动串联直接生成评审稿并停等封板确认）。干净新开 `spec-writer`（禁 `fork`），传封板 SSOT（含 `revision_id`）+ 原 PRD + 目标链接 + 评审重点，交付并保留 `.excalidraw.json` 至 `/tmp/p2d-<id>/diagrams/`。打磨期仅改措辞/配图直 `@spec-writer`；**改已封板硬契约须先刷新 `decisions.md` 与 SSOT（`@impl-writer`）并极窄复验，再刷评审稿**。
2. **结项交付**：输出可直粘 `/orchestrator` 的编码交接摘要（实施稿链接与 `revision_id`、锁定 commit、核心范围与分卷顺序；`/flow new` 托管下需自动开窗时复用 `~/.agents/skills/flow/scripts/handoff_window.py`）；用户确认结项后一次性 `kill` 全部常驻 worker 并按需清理 `/tmp/p2d-<id>/`。
