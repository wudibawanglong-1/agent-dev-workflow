#!/usr/bin/env python3
"""Sync canonical skill & tool subtrees from agent-dev-workflow (SSOT) to standalone flagship repos."""
from __future__ import annotations

import shutil
from pathlib import Path

SSOT = Path(__file__).resolve().parent.parent
IDEA_ROOT = SSOT.parent

TARGETS = {
    IDEA_ROOT / "prd-to-design": [
        ("skills/workflow/prd-to-design", "skills/prd-to-design"),
        ("skills/workflow/design-doc-impl", "skills/design-doc-impl"),
        ("skills/workflow/design-doc-spec", "skills/design-doc-spec"),
        ("skills/engineering/grilling", "skills/grilling"),
        ("skills/engineering/codebase-design", "skills/codebase-design"),
    ],
    IDEA_ROOT / "agent-orchestrator": [
        ("skills/workflow/orchestrator", "skills/orchestrator"),
        ("skills/workflow/review-loop", "skills/review-loop"),
        ("skills/agents/agy", "skills/agy"),
        ("skills/agents/gpt", "skills/gpt"),
        ("tools/review-loop", "tools/review-loop"),
    ],
}

IGNORE = shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc")


def sync_all() -> None:
    for target_repo, mappings in TARGETS.items():
        target_repo.mkdir(parents=True, exist_ok=True)
        for src_rel, dst_rel in mappings:
            src = SSOT / src_rel
            dst = target_repo / dst_rel
            if dst.exists():
                shutil.rmtree(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, ignore=IGNORE)
        print(f"Synced {len(mappings)} assets -> {target_repo}")


if __name__ == "__main__":
    sync_all()
