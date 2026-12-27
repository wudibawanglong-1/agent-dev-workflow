<div align="center">

# Agent Dev Workflow

**Thin-Harness, Heavy-Model Multi-Agent Software Engineering Suite — uniting Adversarial Design (`prd-to-design`), Isolated Orchestrated Delivery (`agent-orchestrator`), Dual-Model ROI Review (`review-loop`), Traceable QA (`gen-test-case`), and a 0-Token Self-Improving Flywheel (`dev-flywheel`).**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+ Stdlib](https://img.shields.io/badge/Python-3.9%2B%20Stdlib%20Only-brightgreen.svg)]()
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-success.svg)]()
[![CI](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml/badge.svg)](https://github.com/wudibawanglong-1/agent-dev-workflow/actions/workflows/ci.yml)

**English** | [简体中文](README_CN.md) | [Architecture Guide](docs/architecture.md)

</div>

---

## Standalone Flagship Repos & Full Suite

This repository is the **complete end-to-end suite & single source of truth** (ready for a top-level Meta-Controller orchestrating Design → Delivery → Review → Self-Improvement). Our two core flagship pillars are also published as standalone repos if you want to adopt just one half:

| Pillar | Standalone Flagship Repo | Role in the Lifecycle |
|---|---|---|
| **1. Adversarial Design** | [**`prd-to-design`**](https://github.com/wudibawanglong-1/prd-to-design) | Turn messy PRDs into dual-reviewed AI SSOT (`impl`) + 3-second human review specs (`spec`) with a Complexity Circuit Breaker |
| **2. Orchestrated Delivery & Review** | [**`agent-orchestrator`**](https://github.com/wudibawanglong-1/agent-orchestrator) | Zero-hook single-window cross-compaction orchestration + atomic `worktree.sh` + zero-dep dual-model `review-loop` CLI |
| **3. Traceable QA** | Included (`skills/engineering/gen-test-case`) | 3-mode evidence discipline (`dual-source`/`requirements-only`/`code-only`) + 12-case eval benchmark |
| **4. Self-Improving Flywheel** | Included (`flywheel/` + `skill-retro`) | 0-Token incremental transcript dossiers, isolated evaluation, GitHub PR governance & async Watch verdicts |
| **5. Meta-Controller *(Roadmap)*** | Coming next | Thin top-level controller dispatching `prd-to-design` → `orchestrator` → `review-loop` end-to-end |

---

## Philosophy: Anti-Rot Layering (Why Not GSD / Superpowers / claude-flow?)

> *"Harness weight is not measured in lines of Python — it is measured in Markdown ceremony, duplicated specs, and tight cross-skill coupling."*

As foundation models get stronger every quarter, rigid workflow frameworks rot. This suite deliberately separates **appreciating engineering assets** from **depreciating prompt scaffolding**:

- **Harden (Appreciating Assets)**: Business invariants & serial counterexamples, pinned Git baselines, atomic worktree isolation & serial landing (`worktree.sh`), clean-room cross-model review (banning coder self-narrative), deterministic lint/privacy/test gates, explicit human authorization boundaries.
- **Keep Razor-Thin (Depreciating Assets)**: Rigid multi-role ceremonies, hardcoded model recipes, private code decomposition prescriptions, heavy background daemons.

### Measured Production Results (500+ Real Engineering Sessions)

| Pillar | Real-World Benchmark |
|---|---|
| **`prd-to-design`** | **-62% peak coordinator context** (`510k → 191k`, 0 compactions); blind dual-review score `7.4 → 8.8/10` |
| **`orchestrator`** | **4.9 hours unattended delivery** (`107 files`, `+30,044 LOC`, 0 merge conflicts, 0 compactions) |
| **`review-loop`** | Non-destructive `git write-tree` snapshots + `DO_NOT_TOUCH` ledger + `1.8x` bloat guard killing infinite fix loops |
| **`dev-flywheel`** | **38–64 retro steps & 10M–28M tokens → 1 command (`<2s`, `0 tokens`, `3–5 KB` dossier)**; 1 weekly wakeup |

---

## Full End-to-End Architecture

```mermaid
flowchart LR
    PRD["PRD / Brief"] --> P2D["1. prd-to-design\nFrozen File Bus\nBlind Competing Design\nComplexity Circuit Breaker"]
    P2D --> IMPL["AI SSOT (impl.md)"]
    P2D --> SPEC["Human Review (spec.md)"]
    IMPL --> ORCH["2. orchestrator\nLive STATE.md Self-Healing\nworktree.sh Atomic Land"]
    ORCH --> CODER["Coder / Fixer\n(agy / Gemini / Claude)"]
    ORCH --> REV["Sterile-Room Reviewer\n(gpt / Codex)"]
    CODER <--> REV
    ORCH --> RLOOP["3. review-loop + gen-test-case\nSharded Dual Review -> ROI Triage\n-> Traceable QA Matrix"]
    RLOOP --> SHIP["Merge & Ship"]
    SHIP -. "Weekly 0-Token Scan /skill-retro" .-> FW["4. dev-flywheel\nIsolated Eval -> GitHub PR\n-> Async Watch"]
    FW -. "Verified Skill PRs" .-> P2D
    FW -. "Verified Skill PRs" .-> ORCH
```

---

## Repository Layout (100% Pure Engineering — Zero Personal Clutter)

```text
agent-dev-workflow/
├── skills/
│   ├── workflow/              # prd-to-design, design-doc-impl, design-doc-spec, orchestrator, review-loop, skill-retro
│   ├── agents/                # agy, gpt (symmetric headless CLI delegation wrappers)
│   └── engineering/           # grilling, codebase-design, gen-test-case (with evals/), find-class, gen-workspace
├── tools/review-loop/         # Standalone zero-dep dual-model code review & fix CLI
├── rules/                     # Composable AGENTS.md (shared.md + gemini.md + codex.md + local override hook)
├── flywheel/                  # Zero-dep Python 3 self-improving flywheel (weekly-only battery-friendly launchd)
├── scripts/sync-flagships.py  # Auto-syncs canonical subtrees to standalone flagship repos via GitHub Actions on push to main
├── manifest.json & install.py # Profile-based installer (--profile design|delivery|qa|flywheel|all) & doctor
└── tests/                     # Automated unit & 3-layer privacy gate test suite
```

---

## 30-Second Quick Start

```bash
git clone https://github.com/wudibawanglong-1/agent-dev-workflow.git
cd agent-dev-workflow

# Preview (dry-run) or install a single pillar / full suite:
python3 install.py --check
python3 install.py --apply --profile design    # or: delivery | qa | flywheel | all
python3 install.py --doctor

# Run full unit test & privacy gate suite
python3 -m unittest discover -s tests -v
```

> **Private Local Extensions**: Keep company/team rules strictly outside Git in `~/.config/dev-flywheel/rules/{gemini,codex}.local.md` and custom secret deny-patterns in `~/.config/dev-flywheel/privacy_extra.txt`. `install.py` merges them locally while keeping your public repo 100% spotless.

---

## License

Released under the [MIT License](LICENSE). Stars, issues, and PRs welcome!
