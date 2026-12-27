#!/usr/bin/env python3
"""Sync canonical skill & tool subtrees from agent-dev-workflow (SSOT) to standalone flagship repos.

Used both locally and by `.github/workflows/sync-flagships.yml`.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

SSOT = Path(__file__).resolve().parent.parent
IDEA_ROOT = SSOT.parent

MAPPINGS: dict[str, list[tuple[str, str]]] = {
    "prd-to-design": [
        ("skills/workflow/prd-to-design", "skills/prd-to-design"),
        ("skills/workflow/design-doc-impl", "skills/design-doc-impl"),
        ("skills/workflow/design-doc-spec", "skills/design-doc-spec"),
        ("skills/engineering/grilling", "skills/grilling"),
        ("skills/engineering/codebase-design", "skills/codebase-design"),
    ],
    "agent-orchestrator": [
        ("skills/workflow/orchestrator", "skills/orchestrator"),
        ("skills/workflow/review-loop", "skills/review-loop"),
        ("skills/agents/agy", "skills/agy"),
        ("skills/agents/gpt", "skills/gpt"),
        ("tools/review-loop", "tools/review-loop"),
    ],
}

IGNORE = shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc", "*.pyo")


def sync_target(target: str, dest: Path, dry_run: bool = False) -> None:
    mappings = MAPPINGS[target]
    if not dry_run:
        dest.mkdir(parents=True, exist_ok=True)
    for src_rel, dst_rel in mappings:
        src = SSOT / src_rel
        if not src.exists():
            raise FileNotFoundError(f"Source path missing in SSOT: {src}")
        dst = dest / dst_rel
        if dry_run:
            print(f"[dry-run] {src_rel} -> {dst}")
            continue
        if dst.exists():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst, ignore=IGNORE)
    verb = "Would sync" if dry_run else "Synced"
    print(f"{verb} {len(mappings)} assets -> {dest}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync flagship subtrees from agent-dev-workflow SSOT.")
    parser.add_argument(
        "--target",
        choices=sorted(MAPPINGS.keys()),
        help="Sync a single flagship target (default: sync all targets).",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        help="Destination directory (required when syncing inside CI; requires --target).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print planned operations without writing files.")
    args = parser.parse_args(argv)

    if args.dest and not args.target:
        parser.error("--dest requires --target")

    targets = [args.target] if args.target else list(MAPPINGS.keys())
    for target in targets:
        dest = args.dest if args.dest else (IDEA_ROOT / target)
        sync_target(target, dest, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
