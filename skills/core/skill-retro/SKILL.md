---
name: skill-retro
description: >-
  在干净新窗口中复用 dev-flywheel 的 0-Token 确定性档案评估单技能或端到端多技能开发工作流的实战表现，
  按对称张力维度与 L0~L4 根因路由给出反膨胀、反钟摆的最小改动方案，经人工拍板后在 ~/agent-dev-workflow 落地并通过 GitHub PR 合入。
  用户复盘某次会话、优化某个 skill/工作流、清理实战顺手改动或对比改版前后效果时使用。
---

# Skill & Workflow 飞轮复盘协议（`skill-retro`）

> **用法**：`/skill-retro [--latest | --conv <id> | <skill> [--last N] | --workflow <需求ID/分支> | --dirty]`

严格遵循**第一性原理 + 工程 ROI**：轻 Harness 重模型、0-Token 取证前置、干净新窗独立评估、全 PR 审批与反钟摆验收。

## 硬红线
1. **禁止自审**：必须在干净新窗口执行，严禁在刚跑完实战的同一窗口直接给自己打分改技能。
2. **禁止现写一次性解析脚本**：先跑 `dev-flywheel dossier` 获取 3–5 KB 浓缩档案，仅对档案指出的特定 `step` 按需点查 `transcript_full.jsonl` 单行。
3. **行预算与 PR 门禁**：任何 `SKILL.md` / `AGENTS.md` / 模板 / 执行脚本的改动必须经用户确认并在 `~/agent-dev-workflow` 通过独立分支 + GitHub PR 合入；超 `12 KB / 120 行` 的技能默认要求主文件净增字节 ≤ 0。
4. **隐私红线**：Commit、PR 描述严禁写入原始 `conversation://<uuid>`、飞书文档 Token、真实群 ID 或聊天原话，统一引用 `Flywheel-Proposal: FW-xxxx`。

## 四步闭环
1. **0-Token 取证**：执行 `dev-flywheel dossier --refresh`（按场景加 `--conv` / `--skill` / `--workflow`）或 `dev-flywheel dirty` 查看未提交 Mode B 改动。
2. **对称诊断与 L0~L4 路由**：同时核对「防太松（漏缺陷/口头红线缺失）」与「防太紧（文档膨胀/过度设计/弹窗返工）」，按优先级路由：**L0 继续观察 → L1 确定性脚本/护栏 → L2 删除/合并/抽象已有条文 → L3 按阶段拆 `references/` → L4 可证伪新规**。
3. **一屏拍板单**：输出 `[问题 + step 锚点] → [L0~L4] → [精简 diff] → [净增行/字节] → [反向钟摆风险]`；重大结构改动先派只读 `/gpt --effort high` 盲审 1 轮。
4. **PR 落盘与 Watch**：在 `~/agent-dev-workflow` 建分支提交（触发本地隐私门禁）、开 GitHub PR 并注册 Watch，由后续 3–5 次真实实战异步回收绿/黄/红结论。
