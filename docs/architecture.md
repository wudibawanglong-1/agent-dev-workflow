# Architecture & Workflow Design

## 1. Layered Design Philosophy

Agent Dev Workflow separates **human/model judgment** from **deterministic engineering guardrails**:

1. **Deterministic 0-Token Shell (`flywheel/`, `install.py`, `worktree.sh`)**: Owns file scanning, privacy blocking, Git worktree isolation, safe fast-forward syncing, budget enforcement, and notification deduplication.
2. **Heavy Model Judgment (Skills & Isolated Evaluator)**: Owns PRD clarification, architectural decomposition, clean-room code review, ROI triage, and root-cause patch generation.
3. **Human-in-the-Loop Governance**: Every runtime prompt (`SKILL.md`, `AGENTS.md`, templates) or script modification goes through a GitHub Pull Request and asynchronous real-world Watch verification.

## 2. Two-Layer Persistence Model (Minimal Local Disk + Cloud Ledger)

- **Cloud SSOT**:
  - **GitHub Repository & PRs**: Authoritative history of all skills, tools, proposals, diffs, and reverts.
  - **Feishu Wiki & Bot DM Cards** *(optional local config)*: Human-readable weekly governance log and mobile approval surface.
- **Minimal Local Cache (`~/.local/state/dev-flywheel/`)**:
  - `state.sqlite` stores compact scan cursors (ignored sessions store `{}` payloads, keeping DB `<100 KB` after `dev-flywheel prune`), open PR tracking, and Watch observation keys.
  - Zero raw transcripts are duplicated; raw evidence stays in existing harness logs and is summarized on-demand into 3–5 KB dossiers.

## 3. Ultra-Light Power & Battery Profile

Default scheduling (`dev-flywheel install-launchd --load`) installs **1 weekly macOS LaunchAgent** (`Sunday 10:00 AM`) — zero continuous daemons, zero 30-minute polling loops, and `<1s` / 0-Token exit when no new high-signal friction occurred. Mid-week retrospectives and PR syncs run on-demand via `/skill-retro` or `dev-flywheel sync`.

## 4. Extension Points

- **New Skills**: Add under `skills/{workflow,agents,engineering,utilities}/<name>/` and register in `manifest.json`.
- **Private Local Overrides**: Place company/personal rules in `~/.config/dev-flywheel/rules/{gemini,codex}.local.md` and custom secret patterns in `~/.config/dev-flywheel/privacy_extra.txt`.
- **New Evaluators**: Implement the 1-method `Evaluator` protocol in `flywheel/evaluate.py` (with verified physical storage isolation to prevent self-loops).
