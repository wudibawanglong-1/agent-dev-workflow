#!/usr/bin/env python3
"""Unified CLI entry point for dev-flywheel."""
from __future__ import annotations

import argparse
import fcntl
import json
import sys
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from flywheel.config import ensure_state_dirs, load_config
from flywheel.scan import check_dirty_repo, query_orch_telemetry, render_dossier, scan_incremental
from flywheel.state import StateStore
import install as installer


def _acquire_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_config()
    ensure_state_dirs(cfg)
    store = StateStore(cfg.db_path)
    stats = scan_incremental(store, cfg, max_age_days=args.days, dry_run=args.dry_run)
    print(json.dumps(stats.__dict__, ensure_ascii=False))
    return 0


def cmd_dossier(args: argparse.Namespace) -> int:
    cfg = load_config()
    ensure_state_dirs(cfg)
    store = StateStore(cfg.db_path)
    if args.refresh:
        scan_incremental(store, cfg, max_age_days=args.days)

    runs = []
    title = "Skill Execution Dossier"
    if args.conv:
        for src in ("agy-ui", "agy-cli"):
            all_r = store.list_runs(limit=500)
            matched = [r for r in all_r if r["source"] == src and r["source_id"].startswith(args.conv)]
            if matched:
                runs = matched[:1]
                title = f"Conversation Dossier ({matched[0]['source_id'][:8]})"
                break
    elif args.workflow:
        all_r = store.list_runs(limit=500)
        runs = [r for r in all_r if args.workflow in (r.get("workflow_key") or "")]
        title = f"Workflow Chain Dossier ({args.workflow})"
    elif args.skill:
        all_r = store.list_runs(limit=500)
        runs = [
            r for r in all_r
            if args.skill in (json.loads(r["signals_json"] or "{}").get("core_skills") or [])
        ][: args.last]
        title = f"Skill Dossier: {args.skill} (last {len(runs)})"
    else:
        runs = store.list_runs(status="scanned", limit=args.last) or store.list_runs(limit=args.last)
        title = f"Latest Combat Runs ({len(runs)})"

    print(render_dossier(runs, redact=not args.raw, title=title))
    return 0


def cmd_dirty(_args: argparse.Namespace) -> int:
    cfg = load_config()
    info = check_dirty_repo(cfg.repo_root)
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cfg = load_config()
    store = StateStore(cfg.db_path)
    prop = store.get_proposal(args.proposal_id)
    if not prop:
        print(f"Proposal not found: {args.proposal_id}", file=sys.stderr)
        return 1
    print(json.dumps(prop, indent=2, ensure_ascii=False))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = load_config()
    ensure_state_dirs(cfg)
    rc = installer.main(["--doctor"])
    telem = query_orch_telemetry(days=7)
    if telem:
        print(f"[doctor] orch-metrics (7d): {json.dumps(telem, ensure_ascii=False)}")
    return rc


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dev-flywheel", description="Personal AI dev-workflow evaluation flywheel")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="0-Token incremental scan of local transcripts")
    sp.add_argument("--days", type=int, default=30)
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_scan)

    dp = sub.add_parser("dossier", help="Render compact 3-5KB Markdown execution dossier")
    dp.add_argument("--conv", default="", help="Conversation ID prefix")
    dp.add_argument("--skill", default="", help="Core skill name")
    dp.add_argument("--workflow", default="", help="Demand ID, branch, or workflow_key substring")
    dp.add_argument("--last", type=int, default=3)
    dp.add_argument("--days", type=int, default=30)
    dp.add_argument("--refresh", action="store_true", help="Run incremental scan before rendering")
    dp.add_argument("--raw", action="store_true", help="Local unredacted view")
    dp.set_defaults(func=cmd_dossier)

    sub.add_parser("dirty", help="Show uncommitted Mode B edits in ~/agent-dev-workflow").set_defaults(func=cmd_dirty)

    shp = sub.add_parser("show", help="Show local proposal details & evidence mapping")
    shp.add_argument("proposal_id")
    shp.set_defaults(func=cmd_show)

    sub.add_parser("doctor", help="Verify symlinks, git hooks, privacy gate, and telemetry").set_defaults(func=cmd_doctor)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
