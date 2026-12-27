<div align="center">

# Agent Dev Workflow

**A battle-tested multi-agent engineering workflow & self-improving skill flywheel — from PRD clarification to dual-model orchestrated delivery, automated code review, and 0-Token skill evolution.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+ Stdlib](https://img.shields.io/badge/Python-3.9%2B%20Stdlib%20Only-brightgreen.svg)]()
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-success.svg)]()
[![CI](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml/badge.svg)](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml)

**English** | [简体中文](README_CN.md) | [Architecture Guide](docs/architecture.md)

</div>

---

## Why This Exists

Most AI coding setups hit the same three walls in real production engineering:

1. **Context collapse on complex features** — One long chat window tries to read the PRD, design the schema, edit 40 files, fix review comments, and write tests until compaction wipes out earlier decisions.
2. **Self-grading blindness** — Asking the same model window that wrote the design or code to review its own output misses P0 bugs, leaks dirty compatibility hacks, and rationalizes mistakes.
3. **Static, bloating skills** — `SKILL.md` prompts get patched ad-hoc mid-task until they bloat past 20KB, causing instruction decay and pendulum regressions (fixing bug leakage bloats output 3x).

**Agent Dev Workflow** solves all three with a single design philosophy:

> **Light Harness, Heavy Model · Heterogeneous Dual-Model Verification · 0-Token Deterministic Shells · First Principles + Engineering ROI**

### Proven Production Benchmarks (Measured Across 500+ Real Engineering Sessions)

| Metric | Before | After |
|---|---:|---:|
| Peak Coordinator Context (`prd-to-design`) | `510k tokens` (compactions + rework) | **`191k tokens` (`-62%`, 0 compactions)** |
| Unattended Multi-Batch Delivery (`/orchestrator`) | Manual babysitting per file | **`4.9h` unattended · `107 files` · `+30k LOC` · 0 conflicts** |
| Fresh-Window Skill Retro Cold Start | `38–64 steps` · `8–16` throwaway scripts · `10M–28M tokens` | **`1 command` · `<2s` · `0 tokens` · `3–5 KB` dossier** |
| Background Battery Overhead (`dev-flywheel`) | High-frequency polling | **1 weekly wakeup (Sunday 10:00), `<0.001%` battery** |

---

## Architecture Overview

### 1. End-to-End Multi-Agent Engineering Pipeline

```mermaid
flowchart LR
    PRD["PRD / Requirements"] --> P2D["/prd-to-design\nDual-engine grilling\n+ Swarm context offload"]
    P2D --> IMPL["design-doc-impl\nAI-codable SSOT"]
    P2D --> SPEC["design-doc-spec\nHuman review doc"]
    IMPL --> ORCH["/orchestrator\nRead-only Plan -> Risk Batches\n-> Ephemeral Git Worktrees"]
    ORCH --> CODER["Coder / Fixer\n(agy / Gemini)"]
    ORCH --> REV["Clean-Room Reviewer\n(gpt / Codex)"]
    CODER <--> REV
    ORCH --> RLOOP["/review-loop\nDual-model Review -> ROI Triage\n-> Incremental Fix Loop"]
    RLOOP --> SHIP["Merge & Ship"]
```

### 2. Self-Improving Skill & Workflow Flywheel (`dev-flywheel`)

```mermaid
flowchart TD
    S["Weekly Schedule (launchd Sun 10:00)\nor On-Demand /skill-retro"] --> SCAN["0-Token Incremental Scanner\nCross-window workflow stitching\n+ friction signal extraction"]
    SCAN --> COND{"New High-Signal\nFriction?"}
    COND -->|"No"| EXIT["Silent Exit (0 Token, <1s)"]
    COND -->|"Yes"| EVAL["Physically Isolated Evaluator\nCODEX_HOME + read-only + ephemeral\nL0~L4 Root-Cause Routing"]
    EVAL --> PR["Isolated Worktree Patch\nUnittest + Privacy Gate + 12KB Budget\n-> GitHub PR"]
    PR --> NOTIFY["Personal Notification Card\n(Feishu Bot DM / CLI)\n30s Mobile PR Merge"]
    NOTIFY --> SYNC["Safe ff-only Sync\n(Never Clobbers Local Edits)"]
    SYNC --> WATCH["Async Watch (Next 3-5 Real Runs)\nGreen / Yellow / Red Verdict\n+ 1-Command Revert PR"]
    WATCH -. "Feeds back into next cycle" .-> SCAN
```

---

## Repository Layout

```text
agent-dev-workflow/
├── skills/
│   ├── workflow/              # End-to-end delivery pipeline skills
│   │   ├── prd-to-design/     # PRD clarification -> dual-reviewed SSOT design
│   │   ├── design-doc-impl/   # AI-codable technical implementation spec
│   │   ├── design-doc-spec/   # Plain-language review doc for PM/QA/Eng
│   │   ├── orchestrator/      # Multi-agent worktree orchestrator + STATE.md self-healing
│   │   ├── review-loop/       # Automated dual-model code review & ROI triage loop
│   │   └── skill-retro/       # Fresh-window 0-Token skill & workflow retrospective
│   ├── agents/                # Multi-model CLI delegation wrappers
│   │   ├── agy/               # Antigravity (Gemini) CLI wrapper with worktree & resume
│   │   └── gpt/               # Codex (GPT) CLI wrapper with sandbox & telemetry
│   ├── engineering/           # Reusable software engineering craft skills
│   │   ├── grilling/          # Relentless architectural stress-testing
│   │   ├── codebase-design/   # Deep-module interface design vocabulary
│   │   ├── find-class/        # Fast Java/Spring entry-point indexer
│   │   ├── gen-test-case/     # Traceable QA test-case & matrix generator
│   │   ├── gen-workspace/     # Multi-repo Git worktree bootstrapper
│   │   └── gen-apifox-visualizer/
│   └── utilities/             # Personal developer productivity skills
│       ├── agy-monthly-token-usage/
│       ├── aily-codex-reuse/
│       ├── meituan-coupon-helper-macos/
│       └── week-report/
├── tools/
│   └── review-loop/           # Standalone Python dual-model review-and-fix CLI
├── rules/                     # Composable AGENTS.md (shared.md + gemini.md + codex.md)
├── flywheel/                  # Zero-dependency Python 3 self-improving flywheel engine
├── docs/                      # Architecture & design documentation
├── tests/                     # Automated unit & safety-gate test suite
├── manifest.json              # Declarative multi-harness skill & rule manifest
└── install.py                 # Safe symlink installer, rule composer & doctor
```

---

## Quick Start

### 1. Clone & Verify

```bash
git clone https://github.com/wudibawanglong-1/agent-dev-workflow.git
cd agent-dev-workflow

# Preview all symlinks & AGENTS.md composition (dry-run, touches nothing)
python3 install.py --check

# Run full unit test & privacy gate suite
python3 -m unittest discover -s tests -v
```

### 2. Install Across Harnesses (Antigravity / Codex / Claude Code)

```bash
# Link skills, tools/review-loop, dev-flywheel CLI, git privacy hooks, and AGENTS.md
python3 install.py --apply
python3 install.py --doctor
```

> **Safe Rule Composition**: `install.py` merges `rules/shared.md` + harness-specific rules + optional private local overrides (`~/.config/dev-flywheel/rules/*.local.md`), and **refuses to overwrite** if it detects manual edits.

### 3. Use the Workflow & Flywheel

```bash
# In your AI coding harness:
/prd-to-design <PRD link or brief>      # Clarify & produce dual-reviewed SSOT
/orchestrator <SSOT link>               # Orchestrate batched worktree coding + clean-room review
/review-loop                            # Dual-model review -> ROI triage -> fix loop
/skill-retro                            # Fresh-window 0-Token skill/workflow retrospective

# From terminal (0-Token deterministic tools):
dev-flywheel dossier --refresh --last 3 # 2s, 0-Token 3-5KB execution dossier
dev-flywheel dossier --workflow <id>    # Stitch Design -> Code -> Review across windows
dev-flywheel dirty                      # Check uncommitted mid-task skill edits
dev-flywheel sync                       # Safely ff-only pull merged GitHub PRs
dev-flywheel revert FW-0001             # Open a clean GitHub Revert PR
dev-flywheel install-launchd --load     # Ultra-light weekly-only macOS scheduler (Sun 10:00)
```

---

## Key Safety & Engineering Principles

- **Zero External Dependencies**: Both `install.py` and the entire `flywheel/` engine use pure Python 3 standard library.
- **Physical Anti-Self-Loop**: Automated evaluations run in an isolated `CODEX_HOME` (`--sandbox read-only --ephemeral`) with separate telemetry paths and pre-registered exclusion IDs so flywheel runs never trigger recursive evaluations.
- **3-Layer Privacy Gate**: `pre-commit`, `commit-msg`, and `pre-push` hooks block secrets, tokens, webhooks, internal IDs, raw conversation UUIDs, and local paths—plus support custom local deny-lists in `~/.config/dev-flywheel/privacy_extra.txt`.
- **Zero-Clobber Local Sync**: Background sync checks `git status --porcelain` and `merge-base --is-ancestor` before `git merge --ff-only --no-overwrite-ignore`. Dirty working trees immediately pause instead of overwriting local edits.
- **L0 → L4 Root-Cause Routing & Anti-Bloat Budget**: Prefer deterministic scripts (L1), deleting/merging prose (L2), or progressive disclosure splits (L3) over adding new prompt rules (L4). Skills exceeding `12 KB / 120 lines` enforce a net-zero byte budget.

---

## Contributing & License

Issues and PRs for generic workflow improvements, new harness adapters, or deterministic verification checks are welcome!

Released under the [MIT License](LICENSE).
