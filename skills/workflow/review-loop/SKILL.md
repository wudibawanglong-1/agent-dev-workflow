---
name: review-loop
description: >-
  Main-controller orchestrated 1-5 round dual-model code review loop: each round
  spawns fresh independent read-only `/agy` (Gemini 4 Neon High) and `/gpt`
  (Codex gpt-6.3-astra; high for R1/complex/final reviews, medium/low for narrow
  delta re-checks) reviewers to avoid context pollution, with large-diff risk
  stratification (Tier 1 core vs Tier 2 boilerplate, tests & R100 renames skipped
  by default) and `/flow` headless delivery compatibility. Use whenever the user asks
  to run review-loop, auto review-and-fix, multi-round code review loop, or mentions
  "review-loop", "自动review修复", "双审自动修", or "循环review".
argument-hint: "[--rounds 1..5] [--base <ref>] [--committed-only] [--spec <path>] [--check-cmd <cmd>] [--blast-radius|--no-blast-radius] [--dry-run]"
---

# Review-Loop Skill（主控编排 · 每轮全新双审 · 零阻塞收敛）

当前窗口作为**唯一主控与 ROI 裁决官**，编排 **1~5 轮（默认上限 3 轮）**异构双审闭环：每轮并行启动**全新独立只读** `/agy` + `/gpt` 避免上下文污染与锚定偏见，由主控结合当前业务上下文与源码查证做第一性原理裁决与定向修复，**一旦阻塞项清零立即收敛结束**。

## 定位边界与铁律

- **职责与零耦合**：100% 独立可单跑、严禁读写飞书台账；编码拆批由 `/orchestrator` 独占；被 `/flow` 托管时仅按契约执行指定范围终审，不自行决定是否调用。
- **Reviewer 每轮必开新**：双审严禁传 `--conversation` / `--resume`，每轮全新只读（`agy --mode plan` ∥ `gpt --sandbox read-only`，自动透传 `--skip-repo-hook` / `SKIP_REPO_QUALITY_HOOK=1`，兼容 `SKIP_JAVA_QUALITY_HOOK=1`）。
- **默认跳过噪音**：测试文件（如 `src/test/**`、`*Test.java`、`*_test.*`、`*.spec.*`、`*_test.cc` 或仓配置 `test_paths`）、`R100` 纯重命名及二进制/锁文件默认 0-Token 跳过；核查事务/Lua/索引/并发/内存等测试保真度时按需点查，或显式传 `--include-tests`。
- **防补丁螺旋**：R2+ 仅审上轮修复的精确增量 Diff 并附精简 `ledger.md`（禁重提 `WONT_FIX` / `ASK_HUMAN`，禁发散新 `P2`）。
- **严禁擅自提交**：除非用户或外层 `/flow` 明确要求，禁止 `git commit` / `git push`。
- **后台兜底**：仅用户显式要求脱离当前窗口后台跑时，回退独立 CLI `~/.local/bin/review-loop`。

## 参数映射

- **轮次与基准**：`--rounds 1..5`（默认 3，合入前终审推荐 2，零阻塞即收）；`--base` 默认 `origin/master`（回退 `origin/main` → `HEAD`，未提交改动用 `--base HEAD`；分支已合主干时必传实际交付基准 `start_sha`）；`--committed-only` 仅审已提交。
- **上下文与门禁**：`--spec <path>`（实施稿，按需查禁内联；同目录 `common.md` 一并参考）、`--check-cmd "<cmd>"`、`--blast-radius` / `--no-blast-radius`（强制开/关 Diff 外影响面核查，默认由脚本按高危信号自动判定）、`--dry-run`（仅跑 R1 裁决不改代码）、`--include-tests`、`--out-dir <path>`。

## 标准闭环流程

确定性 Git 快照、分层、影响面信号与漏修核对统一走极薄助手：`HELPER=~/.agents/skills/review-loop/scripts/review_helper.py`

### R0. 初始化、洁净闸门与 Blast-Radius 预检

1. 运行 `python3 "$HELPER" init`（透传 `--base` / `--committed-only` / `--include-tests` / `--blast-radius` / `--no-blast-radius` / `--out-dir`），获取 `out_dir`、`initial_tree`、分层分片（`tier1_chunks`、`tier2_chunks`、`is_large_diff`、`file_map_file`）及 0-Token 高危信号（`needs_blast_radius`、`blast_radius_triggers`）。
2. **洁净闸门**：`--committed-only` 且 `dirty_overlap_files` 非空 → 暂停提示 `git stash` 或提交（无头返 `BLOCKED`）；`chunks` 为空须核清是无生产增量还是基准选错，后者返 `BLOCKED` 而非假 `PASS`。初始化 `<out_dir>/ledger.md`。
3. **高危变更 Diff 外影响面核查（Blast-Radius，仅 `needs_blast_radius == true` 时触发）**：
   - 针对 `blast_radius_triggers` 命中的公共库/依赖/契约/基础设施或跨模块核心文件，由主控只读检索 **Diff 外一至两跳调用方、MQ/RPC 消费方、序列化/配置依赖**，沉淀精炼 `<out_dir>/blast-radius.md`（紧扣高危影响面，禁贴大段源码），仅列：① Diff 外依赖点（`文件:行号`）；② 须守住的跨边界安全假设（序列化/旧数据/锁/资源隔离）；③ 可实证验证命令或单测点（不靠口头宣称“兼容”）。普通单模块改动不触发（0 开销）。

### R1 大 Diff 分层漏斗（`is_large_diff == true`）

1. **Tier 1 / Tier 2 分层**（涉外部契约/序列化/状态枚举须人工提级为 Tier 1）：`tier1_chunks` 走 `agy`（`gemini-4-neon-high`）∥ `gpt` 双审精审；`tier2_chunks`（纯数据结构/样板层，如 DTO/VO/Entity/Enum/Converter/生成的 Schema·类型定义）仅派 1 次单模型轻审（`gemini-4-neon-high`）快扫硬规范。
2. **跨片契约**：已有 `--spec` 直接引用章节，不另造 `contract-brief.md`；仅无 `--spec` 或跨片新增契约差异时补精简 `<out_dir>/contract-brief.md`。
3. **分波次推进**：按依赖顺序（契约/数据/消费 → 核心编排）分波次回收并去重写入 `ledger.md`，防主控窗口撑爆。

### 循环 Round `N` = `1 .. max_rounds`

#### Step 1：并行拉起全新只读双审（`agy` ∥ `gpt`）

- 默认模型：`/agy` 用 `gemini-4-neon-high`（每轮全新隔离只读 `--mode plan`），`/gpt` 用 `gpt-6.3-astra`（`--sandbox read-only`；**R1 全量初审与复杂/高危/终审默认 `--effort high`**，仅 R2+ 极窄增量复审或简单核查降为 `medium`/`low`；显式指定时按原值透传）。
- 用 `run_agy.sh` 与 `run_gpt.sh` **并发后台拉起、等自然退出（禁轮询）**；每轮必开新会话。任一 Tier 1 分片双模型均失败（0 覆盖）直接报 `BLOCKED`，禁宣布 `PASS`；单模型失败须在报告注明实际覆盖。
- **双审提示词约束**（落盘用 `--prompt-file` 传参）：
  - **R1 全量初审**：直传本片 diff 路径 + `file-map.md`（多片时）+ 可选一手源路径（`--spec` / `common.md` / `req.md` / `baseline.md` / `pre-impl-hazards.md` / `contract-brief.md`，**只传路径不内联**，按需直读原文与源码）+ `<out_dir>/blast-radius.md`（**存在时必核查 Diff 是否破坏所列外部依赖假设**）；首行输出 `VERDICT: FINDINGS | LGTM`，正文自由展开实证发现（`[P0|P1] file:line — 标题`、触发链路与最小修法，低价值 P2 省略）；无实质问题回 `VERDICT: LGTM` 并附已核验不变量与源码锚点（禁无证据纯 `LGTM`）。
  - **R2+ 增量复审**：**仅传 `r<N-1>-delta.diff` + `<out_dir>/ledger.md`**（触及外部契约附 `blast-radius.md`/一手源路径）；沿用首行 `VERDICT` + 轻量化实证格式，只查 ① 上轮 `FIXED` 是否到位；② 是否引入新 `P0`/真 `P1`；禁重提 `WONT_FIX`/`ASK_HUMAN` 或发散 `P2`。
- 回收统一 `--save-result <out_dir>/r<N>-{agy,gpt}.md` 原子落盘，不在主控回复贴全文。

#### Step 2：当前主控独立核实与第一性原理裁决

去重合并双审意见（标出 `agy+gpt` 双审共识 vs 单审独报），结合当前会话上下文、`common.md` 既有拍板与源码点查逐条裁决并追加到 `<out_dir>/ledger.md`：

| 裁决 | 阻塞？ | 判定标准 |
|---|---|---|
| **`FIX`** | **是** | 核实为真的 `P0`（确定性 Bug、数据错乱/安全、仓库 `AGENTS.md` 硬规范违规）或高 ROI 真 `P1` |
| **`SIMPLIFY`** | **是** | 真实风险但主路径不应复杂化，可用不引入额外状态/职责的轻量方案（Fail-Fast/关键日志/唯一约束）治本 |
| **`WONT_FIX`** | 否 | 源码核实为误报；已有外围兜底（事务/MQ重试/幂等/补偿）；防御代价大于风险；纯风格/范围外重构（单审 `P2` 快速剪枝） |
| **`ASK_HUMAN`** | 视情况 | 确涉核心资损、不可逆语义、架构级改动或契约/范围冲突（哪怕仅改 1 行口径）；**交互模式阻塞级当场暂停问用户，无头模式立即 `FUSE` 退出交外层** |

- **收敛判定（统一 `PASS` 语义）**：仅当**目标范围可证明已覆盖、必修项已闭合、最后一次语义修改已经复验且无未处理阻塞**时返回 `PASS`；`--dry-run` 仅完成 R1 裁决时，**若有阻塞项严禁报告代码 `PASS`**，如实报待修结论（无头模式下返回 `BLOCKED`）。若达到轮次上限但本轮刚改完代码尚未复验，返回 **`FUSE`**。
- **熔断保护**：修复反复破坏同一不变量、无收敛进展或改动复杂度失控 → **立即暂停并保留 `<out_dir>`，返回 `FUSE`**。

#### Step 3：定向治本修复 + 校验 + 漏修门禁

1. 记录修复前快照（提取 JSON 中的 `tree` 字段）：
   ```bash
   pre_fix_tree=$(python3 "$HELPER" snapshot | python3 -c "import json,sys; print(json.load(sys.stdin)['tree'])")
   ```
2. **定向修复**：按上下文与隔离需求由主控直修或派 `/agy --mode accept-edits`（默认 `gemini-4-neon-high`，传批准清单、`DO_NOT_TOUCH` 及 `--hook-files`）；`--check-cmd` 失败允许 Fixer `--conversation` 热续接，下轮 Reviewer 仍强制新开。
3. **编译/门禁校验**：如提供 `--check-cmd`（或仓库约定的最小构测/门禁，如 Java 最小模块 `test-compile` / `dev-hooks`、Go `go test -race`、C++ `cmake/ctest`、Web `typecheck/build`、Python `pytest`），执行并将日志落盘 `<out_dir>/check-r<N>.log`。重试仍失败 → 保留 `<out_dir>`、输出 `pre_fix_tree` 回滚提示并终止（`FUSE` / `BLOCKED`）。
4. **精确增量与漏修门禁**：
   ```bash
   python3 "$HELPER" delta --pre "$pre_fix_tree" \
     --expected-files "<逗号分隔的批准文件路径>" \
     --out "<out_dir>/r<N>-delta.diff"
   ```
   - `untouched_expected_files` 非空 → **禁止静默记为 `FIXED`**，当场补修或说明根因改点后更新账本。
   - `has_any_change == false` → 停止并如实报告；`has_any_change == true` 但 `has_delta == false`（含测试/锁文件/纯重命名等过滤项）→ 核对 `all_changed_files` 均属非阻塞低风险变更且 `--check-cmd` 通过后更新账本收敛，禁向 Reviewer 发空 delta。
   - 更新 `<out_dir>/ledger.md`，若仍有轮次预算则携 `r<N>-delta.diff` 进入 Round `N+1`；否则按 `FUSE` 收口上报未复验修改。

## 与 `/flow` 集成契约（无头运行兼容）

当被 `/flow deliver` 收尾交付拉起时，遵循以下边界契约（单窗交互跑完全不变）：
- **无头零挂起**：严禁停等交互确认；遇阻塞级 `ASK_HUMAN`（契约/范围冲突）、反复破坏同一不变量不收敛，或轮次耗尽仍有未复验修改，写明现场与 `<out_dir>/ledger.md` 后以 **`FUSE`** 退出；遇工具故障/脏文件重叠/错误空范围/分片 0 覆盖以 **`BLOCKED`** 退出。
- **现场保护**：同范围续跑复用原 `<out_dir>` 裁决；范围变化时换用新 `--out-dir`，不覆盖上一次未闭合现场。
- **标准结论回传**：最终报告顶部明确输出 `result: PASS | FUSE | BLOCKED`、`code_changed: true | false`、`initial_tree`、`rounds_run` 与 `<out_dir>` 路径，方便 `/flow` 决定是否重跑构测并 commit/push 刷新 `feature_sha`（或按 4 类停机条件写 Base `blocker`）。

## 最终交付汇报

输出精炼中文报告：
1. **收敛状态**：`result`、`code_changed`、执行轮次与终止原因、`initial_tree`（附 `git diff <initial_tree>` 整体对比命令）；
2. **✅ 已修复阻塞项**：按轮次列 `文件:行号`、来源与治本改法；
3. **⏭️ 已拦截非阻塞 / 过度防御项**：精炼列出拒绝理由；
4. **❓ `ASK_HUMAN` 待拍板项 & ⚠️ 告警**（如有）。
5. 正常收敛且无外层审计保留要求时清理 `<out_dir>`；异常/熔断/有未决项时保留 `<out_dir>` 并打印路径。
