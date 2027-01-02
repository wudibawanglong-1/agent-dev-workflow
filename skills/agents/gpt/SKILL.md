---
name: gpt
description: 用户要求调用 Codex CLI（codex）、GPT 或 OpenAI 模型，把任务委派给 codex 做代码调研、线上排查、单测编写、编译验证、编码实现、代码审查、测试用例生成、L1 集成测试、L2 环境验证或上线文档核查时，从当前会话交接上下文并取回执行结果。支持指定模型、推理深度、会话续接、Hook 控制与临时 worktree 隔离。
argument-hint: "[--model <模型ID>] [--effort <推理深度>] [--resume <会话ID>] [交给目标模型的任务]"
---

读取用户本轮请求与当前会话讨论，整理交接指令后调用 `~/.agents/skills/gpt/scripts/run_gpt.sh` 执行委派。交接应包含目标、背景、已确认决策、待确认项、工作目录、操作范围与交付要求；**直接传递一手源文档/基线/排雷路径供按需直读（不做有损二手转述）**，省略无关聊天与凭据。

Codex 会自动加载 `~/.codex/AGENTS.md` 与项目 `AGENTS.md`，交接指令不要复制通用规则原文，只写本次任务特有约束与新确认决策。

## 模型选择

- 默认模型：`gpt-6.3-astra`，常规任务默认 `medium`（`low` / `medium` / `high` / `xhigh`）；**架构设计、复杂方案评审、核心/终审 Code Review 默认 `--effort high`**，已知脚本、冒烟、简单追问或极窄增量复核用 `low` / `medium`（高风险并发/资金问题复审不因 R2+ 降档）。
- 显式指定模型或推理深度时按原值透传，不确定可用时绝不猜测改写，报错如实反馈，不静默回退默认模型。
- 简称映射：“gpt 6.3”/“6.3” → `gpt-6.3-astra`；`mid` → `medium`。
- 返回结果时注明实际模型 ID、推理深度与 `session_id`。

## 调用（统一走 `run_gpt.sh`）

`run_gpt.sh` 自动挂载精简 profile `exec-lean`（屏蔽重型桌面/浏览器 MCP，确需浏览器时传 `--profile none`），提取 `session_id` 与 `tokens_used` 写入 `meta.json` 并输出 `key=value` 摘要。

```bash
~/.agents/skills/gpt/scripts/run_gpt.sh \
  --model 'gpt-6.3-astra' \
  --effort 'medium' \
  --sandbox 'danger-full-access' \
  --cwd "$(pwd)" <<'DELEGATION_PROMPT'
<交接指令>
DELEGATION_PROMPT
```

### 关键参数与纪律

1. **沙箱与仓库质量 Hook 控制**：
   - **纯静态代码审查**强制传 `--sandbox read-only`（脚本自动注入 `SKIP_REPO_QUALITY_HOOK=1` 与 `SKIP_JAVA_QUALITY_HOOK=1`；可传 `--save-result <路径>` 由脚本原子落盘）。
   - 凡**只读 L1 验证、L2 环境验证、线上排查、测试用例生成、上线文档核查或文档/脚本类非核心代码任务**，即使因需联网/工具使用 `danger-full-access` 或 `workspace-write`，也**必须显式传 `--skip-repo-hook`**（`--skip-java-hook` 为兼容别名，强制开启用 `--enable-repo-hook`），防止 Stop Hook 扫描无关改动并覆盖 `result.txt`。
   - 仅当本轮实际编改受 Hook 校验的源码/单测（如 Java）时保留 Hook，共享工作区配合 `--hook-files`（或用 `--worktree` 隔离，worktree 内不提前 `git commit`）。
2. **双输出协议**：可写沙箱的审查/验收/排查任务要求 Codex 将完整报告与日志写入指定绝对路径，`result.txt` 仅留精炼执行摘要（结论、关键风险/阻塞项、P0/P1/P2 计数与产物路径，禁贴大段全文）；`--sandbox read-only` 时严禁要求 Codex 自行写盘，直接传 `--save-result <目标路径>`（仅 `exit=0` 且非空时原子写入并回显 `saved_result=`）。Code Review 必读真实 `git diff` 与源码，不依赖转述。
3. **热会话续接与隔离**：同任务增量追问/复审传 `--resume <session_id>`（禁与 `--worktree` 混用，且**严禁复用编码会话充当独立验收审官**）；验收独立 worktree 直接传 `--cwd "$worktree_dir"`。非 Git 目录自动补 `--skip-git-repo-check`。

## 快捷路由与委派契约

- **测试用例生成（`$gen-test-case`）**：固定 `--skip-repo-hook`（只读代码仓），严禁手写压缩条数或强制 1:1 压扁为粗粒度方案编号；可执行矩阵强制纯数字 `TC-<digits>` 编号，域/模块放独立列。
- **三段测试交接与并发底线**：连续委派「`$gen-test-case` → L1 → L2」时，沿用同一 `<test_dir_root>/<deliverable_id>/` 目录（严禁污染 Git 工作区）透传 `context-pack.md`、`matrix.md`、非易失 `matrix.baseline.md`、Surefire 目录与飞书用例 URL；并行 L1/L2 前先过 0-Token 预检（阻塞直接回报）；**同工作目录禁并行多个 `mvn`，共享测试容器跨 worktree 必须串行**。
- **部署与 L2 放行判据**：不在本技能重复定义，统一以仓库 `AGENTS.md`、项目测试适配器及 `/flow` 交付契约（`flow/references/delivery-contract.md` §4）为唯一事实源。
- **上线文档与发版前置核查**：固定 `--skip-repo-hook`、严格只读；多仓库联动需求同时传入额外仓库路径合并盘点。

## 等待与回收

后台调用等待自然退出，不重复派发；按 `exit` 与 `meta.json` 判断结果。短结果直接带回并清理 `result_dir`，长报告带回摘要与绝对路径，失败如实报告 `stderr.log` 关键错误。
