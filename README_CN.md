<div align="center">

# Agent Dev Workflow

**「轻 Harness、重模型」端到端多 Agent 研发工程套件：整合对抗式设计（`prd-to-design`）、隔离编排交付（`agent-orchestrator`）、双模型 ROI 审查（`review-loop`）、可追溯测试用例（`gen-test-case`）与 0-Token 自我改进飞轮（`dev-flywheel`）。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+ 纯标准库](https://img.shields.io/badge/Python-3.9%2B%20纯标准库-brightgreen.svg)]()
[![零外部依赖](https://img.shields.io/badge/Dependencies-Zero-success.svg)]()
[![CI](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml/badge.svg)](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml)

[English](README.md) | **简体中文** | [架构设计详解](docs/architecture.md)

</div>

---

## 全套大仓 & 独立旗舰仓矩阵

本仓库是**完整端到端工程套件与唯一事实源**（为后续总控 Skill 串联 `prd-to-design → orchestrator → review-loop` 预留统一底座）；同时，最核心的两大支柱也已拆分为**独立公开旗舰仓**，方便按需单独引入：

| 核心支柱 | 独立旗舰仓 | 核心定位与亮点 |
|---|---|---|
| **1. 对抗式需求与方案设计** | [**`prd-to-design`**](https://github.com/wudibawanglong-1/prd-to-design) | 冻结文件总线 + 严禁 `fork` 防废案回魂 + 盲出竞争方案 + 复杂度硬熔断器 + AI 实施稿（`impl`）与 3 秒人类评审稿（`spec`）双稿分离 |
| **2. 多 Agent 编排与双审修复** | [**`agent-orchestrator`**](https://github.com/wudibawanglong-1/agent-orchestrator) | 零 Hook 单窗口跨压缩自愈（`STATE.md` ↔ Git 对账）+ 613 行原子锁 `worktree.sh` + 无菌室异构验收 + 零依赖 `review-loop` CLI（`DO_NOT_TOUCH` 账本 + `1.8x` 膨胀熔断） |
| **3. 可追溯 QA 用例工程** | 内置 (`skills/engineering/gen-test-case`) | 三态证据纪律（禁止把 Bug 代码当预期结果）+ 12 题基准评测集 `evals.json` |
| **4. 0-Token 自我改进飞轮** | 内置 (`flywheel/` + `skill-retro`) | 50 步手工复盘压成 2 秒 0-Token 3–5 KB 档案；每周日 10:00 单一省电周扫 + 物理隔离评估 + GitHub PR + 飞书卡片/Wiki 云端沉淀 |
| **5. 总控编排 Skill *(规划中)*** | 即将推出 | 顶层薄控制面，自动调度 `prd-to-design → orchestrator → review-loop` 全链路交付 |

---

## 核心哲学：抗腐烂分层（为什么不用 GSD / Superpowers / claude-flow？）

> **“Harness 的轻重不是用 Python 行数衡量的，而是用 Markdown 仪式感、重复抄写的规约和跨技能紧耦合衡量的。”**

模型每季度都在变强，重型多 Agent 框架和过度繁琐的提示词仪式会迅速腐烂。本套件严格区分**增值资产**与**贬值资产**：
- **值得加硬的增值资产**：业务不变量与串行反例、精确 Git 基线、原子 Worktree 隔离与串行合入、无菌室跨模型审查（严禁喂编码方自述）、确定性门禁/单测与明确人工授权边界。
- **必须保持极薄的贬值资产**：僵化多角色剧本、写死私有方法拆分的局部配方、常驻重型后台守护进程。

### 500+ 真实工程会话实测成绩

| 支柱 | 真实工程数据 |
|---|---|
| **`prd-to-design`** | 主控峰值上下文 **-62%**（`510k → 191k`，0 压缩）；双模型盲审质量 **7.4 → 8.8 / 10** |
| **`orchestrator`** | **4.9 小时无人值守交付 107 文件 / +30,044 行 / 0 合并冲突 / 0 压缩** |
| **`review-loop`** | 临时 `git write-tree` 零污染快照 + 模块分片 + `DO_NOT_TOUCH` 账本终结无限打补丁死循环 |
| **`dev-flywheel`** | 新窗复盘冷启动从 **38–64 步 / 10M–28M Token → 1 条命令（<2s, 0 Token）**；每周仅唤醒 1 次 |

---

## 30 秒快速上手（支持按模块 `--profile` 安装）

```bash
git clone https://github.com/wudibawanglong-1/agent-dev-workflow.git
cd agent-dev-workflow

# 1. 干跑预览或按需安装单个支柱 / 全套
python3 install.py --check
python3 install.py --apply --profile design    # 可选: design | delivery | qa | flywheel | all
python3 install.py --doctor

# 2. 跑通单测与三道隐私门禁
python3 -m unittest discover -s tests -v

# 3. 推送 main 后，GitHub Actions 自动校验单测+隐私门禁并同步变更至 prd-to-design 与 agent-orchestrator 独立旗舰仓
#    （也支持本地预演：python3 scripts/sync-flagships.py --dry-run）
```

---

## 开源协议

基于 [MIT License](LICENSE) 开源，欢迎 Star、Issue 与 PR！
