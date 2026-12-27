<div align="center">

# Agent Dev Workflow

**经过 500+ 次真实工程会话实战打磨的多 Agent 开发工作流与 0-Token 自我改进飞轮：打通「需求澄清 → 双审详设 → 多 Agent 隔离编排 → 双审自动修复 → 技能自迭代闭环」。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+ 纯标准库](https://img.shields.io/badge/Python-3.9%2B%20纯标准库-brightgreen.svg)]()
[![零外部依赖](https://img.shields.io/badge/Dependencies-Zero-success.svg)]()
[![CI](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml/badge.svg)](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml)

[English](README.md) | **简体中文** | [架构设计详解](docs/architecture.md)

</div>

---

## 为什么做这套体系？

深度使用 AI Coding（Antigravity / Codex / Claude Code）落地真实复杂工程时，几乎所有人都会撞上三堵墙：

1. **单窗口上下文崩溃**：一个窗口里既读 PRD、又写详设、又改 40 个文件、又修 Review，上下文一压缩，前面拍板的约束全丢。
2. **模型自审盲区**：让刚写完方案/代码的同一个窗口自己审查，极易为自己辩护、漏掉 P0 缺陷或塞脏兼容代码。
3. **Skill 越补越肿 & 钟摆退化**：实战里随手打补丁，让 `SKILL.md` 膨胀到 20KB+ 导致规则衰减；或者为了防漏 Bug 加重约束，结果文档暴涨 3 倍。

本仓库用一套极简工程哲学解决这三个问题：

> **轻 Harness、重模型 · 异构双模型无菌室审查 · 0-Token 确定性薄壳 · 第一性原理 + 工程 ROI**

### 实战硬核数据（基于 500+ 真实开发会话实测）

| 核心指标 | 优化前 | 优化后 |
|---|---:|---:|
| 设计主控峰值上下文（`prd-to-design`） | `510k tokens`（触发压缩与大量返工） | **`191k tokens`（-62%，0 压缩）** |
| 无人值守多批次交付（`/orchestrator`） | 逐文件人工盯盘 | **`4.9 小时` 无人值守 · `107 文件` · `+30k 行` · 0 冲突** |
| 新窗复盘技能冷启动成本 | `38–64 步` · 现写 `8–16` 段 Python · `10M–28M tokens` | **`1 条命令` · `<2 秒` · `0 Token` · `3–5 KB` 档案** |
| 后台调度电量开销（`dev-flywheel`） | 高频轮询耗电 | **每周日 10:00 仅唤醒 1 次（近乎 0 耗电）** |

---

## 核心架构：双闭环设计

### 1. 端到端多 Agent 开发交付流水线

```mermaid
flowchart LR
    PRD["需求 / PRD"] --> P2D["/prd-to-design\n双引擎拷问 + Swarm 上下文卸载"]
    P2D --> IMPL["design-doc-impl\nAI 可编码唯一事实源"]
    P2D --> SPEC["design-doc-spec\n面向人看的评审稿"]
    IMPL --> ORCH["/orchestrator\n只读 Plan -> 风险拆批\n-> 隔离 Git Worktree"]
    ORCH --> CODER["编码 / 修复\n(agy / Gemini)"]
    ORCH --> REV["无菌室只读审查\n(gpt / Codex)"]
    CODER <--> REV
    ORCH --> RLOOP["/review-loop\n双审 -> ROI 分诊 -> 增量修复"]
    RLOOP --> SHIP["合入上线"]
```

### 2. 周度轻量自我改进飞轮（`dev-flywheel`）

```mermaid
flowchart TD
    S["每周日 10:00 定时周扫 (launchd)\n或随时手动 /skill-retro"] --> SCAN["0-Token 增量扫描\n跨窗口工作流串链 + 摩擦信号提取"]
    SCAN --> COND{"存在高信号\n摩擦或退化?"}
    COND -->|"否"| EXIT["0 Token 静默退出 (<1s)"]
    COND -->|"是"| EVAL["物理隔离评估器\n独立 CODEX_HOME + read-only + ephemeral\nL0~L4 根因路由"]
    EVAL --> PR["隔离 Worktree 生成补丁\n单测 + 隐私门禁 + 12KB 行预算\n-> GitHub PR"]
    PR --> NOTIFY["飞书机器人私聊卡片\n+ 飞书 Wiki 云端日志\n手机 30 秒审批 Merge"]
    NOTIFY --> SYNC["安全 ff-only 回流\n(脏工作区立即停手，绝不覆盖手改)"]
    SYNC --> WATCH["自动挂 Watch (盯下 3~5 次真实实战)\n绿 / 黄 / 红 验收 + 一键 Revert PR"]
    WATCH -. "进入下一轮真实迭代" .-> SCAN
```

---

## 仓库目录结构（开箱即用，4 大技能分区）

```text
agent-dev-workflow/
├── skills/
│   ├── workflow/              # 核心端到端开发流（6 个）
│   │   ├── prd-to-design/     # 需求澄清 -> 双审封板 SSOT 编排 SOP
│   │   ├── design-doc-impl/   # 面向 AI 编码与后端深审的技术实施方案
│   │   ├── design-doc-spec/   # 面向产品/测试/研发的直白技术评审稿
│   │   ├── orchestrator/      # 多 Agent 编排编码协议（隔离 worktree + STATE.md 自愈）
│   │   ├── review-loop/       # Codex + Gemini 双审 -> ROI 分诊 -> 自动修复循环
│   │   └── skill-retro/       # 干净新窗 0-Token 技能与工作流复盘协议
│   ├── agents/                # 异构模型 CLI 委派层（2 个）
│   │   ├── agy/               # Antigravity (Gemini) CLI 封装（支持 worktree 与热续接）
│   │   └── gpt/               # Codex (GPT) CLI 封装（支持只读沙箱与遥测统计）
│   ├── engineering/           # 通用软件工程能力技能（6 个）
│   │   ├── grilling/          # 方案设计压力拷问
│   │   ├── codebase-design/   # 深模块接口设计词典
│   │   ├── find-class/        # Java/Spring 入口类毫秒级检索器
│   │   ├── gen-test-case/     # 可追溯 QA 测试用例与矩阵生成
│   │   ├── gen-workspace/     # 多仓特性分支 Git Worktree 一键初始化
│   │   └── gen-apifox-visualizer/
│   └── utilities/             # 个人研发效率小工具（4 个）
│       ├── agy-monthly-token-usage/
│       ├── aily-codex-reuse/
│       ├── meituan-coupon-helper-macos/
│       └── week-report/
├── tools/
│   └── review-loop/           # 独立双审自动修复 Python CLI
├── rules/                     # 模块化 AGENTS.md（shared.md + gemini.md + codex.md）
├── flywheel/                  # 纯 Python 3 标准库自迭代飞轮核心引擎
├── docs/                      # 完整架构与流程设计文档
├── tests/                     # 确定性单测与隐私门禁测试套件
├── manifest.json              # 声明式多端安装清单（AGY / Codex / Claude Code）
└── install.py                 # 一键软链安装、规则合成与体检脚本
```

---

## 30 秒快速上手

```bash
# 1. 克隆仓库并体检预览（只读，不改动本机文件）
git clone https://github.com/wudibawanglong-1/agent-dev-workflow.git
cd agent-dev-workflow
python3 install.py --check

# 2. 跑通全部单测与隐私门禁校验
python3 -m unittest discover -s tests -v

# 3. 一键安装软链、全局规则与 Git 隐私钩子
python3 install.py --apply
python3 install.py --doctor
```

### 日常使用速查

```bash
# 对话窗口内使用开发工作流：
/prd-to-design <PRD 链接或描述>          # 需求澄清 + 产研/实施双稿
/orchestrator <实施方案链接>             # 风险拆批 + 隔离 worktree 编码与无菌室验收
/review-loop                            # 双模型自动 Review 与 ROI 修复闭环
/skill-retro                            # 干净新窗复盘技能或工作流

# 终端 0-Token 工具命令：
dev-flywheel dossier --refresh --last 3 # 2 秒 0 Token 生成 3-5KB 浓缩复盘档案
dev-flywheel dossier --workflow <ID>    # 跨窗口串起「设计 -> 编码 -> Review」时间线
dev-flywheel dirty                      # 排查实战中顺手改的未提交内容
dev-flywheel sync                       # 安全 ff-only 拉回 GitHub 已合入 PR
dev-flywheel revert FW-0001             # 为退化提案一键创建 GitHub 回滚 PR
dev-flywheel prune                      # 压缩本地状态库至极简体积 (<100KB)
dev-flywheel install-launchd --load     # 安装超轻量每周日 10:00 单一定时周扫（省电）
```

> **私有扩展机制**：公司或个人专属规则放在 `~/.config/dev-flywheel/rules/{gemini,codex}.local.md`，额外敏感词拦截规则放在 `~/.config/dev-flywheel/privacy_extra.txt`，`install.py` 自动合成到本机生效，**绝不进入公共仓库**。

---

## 开源协议

基于 [MIT License](LICENSE) 开源，欢迎 Star、Fork 与 PR 共建！
