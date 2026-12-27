#!/usr/bin/env python3
"""Declarative manifest installer, AGENTS.md composer, and doctor for agent-dev-workflow."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent
HOME = Path.home()
STATE_FILE = HOME / ".local/state/dev-flywheel/install_state.json"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_manifest(repo_root: Path = REPO_ROOT) -> dict:
    return json.loads((repo_root / "manifest.json").read_text(encoding="utf-8"))


def load_state(state_file: Path = STATE_FILE) -> dict:
    if state_file.exists():
        return json.loads(state_file.read_text(encoding="utf-8"))
    return {"rules_sha": {}}


def save_state(state: dict, state_file: Path = STATE_FILE) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def compose_rules(rule_cfg: dict, repo_root: Path, home: Path) -> bytes:
    parts: List[str] = []
    for rel in rule_cfg["sources"]:
        src = repo_root / rel
        if src.exists():
            parts.append(src.read_text(encoding="utf-8").strip())
    local_rel = rule_cfg.get("local_override")
    if local_rel:
        local_file = home / local_rel
        if local_file.exists():
            parts.append(local_file.read_text(encoding="utf-8").strip())
    return ("\n\n".join(p for p in parts if p) + "\n").encode("utf-8")


def _link_status(src: Path, dst: Path) -> str:
    if dst.is_symlink():
        return "ok" if dst.resolve() == src.resolve() else "relink"
    if dst.exists():
        return "replace_dir" if dst.is_dir() else "replace_file"
    return "create"


def _apply_symlink(src: Path, dst: Path, *, force: bool = False) -> str:
    status = _link_status(src, dst)
    if status == "ok":
        return "ok"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if status == "relink":
        dst.unlink()
    elif status in {"replace_dir", "replace_file"}:
        if not force:
            return f"blocked_existing:{dst}"
        if dst.is_dir():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    dst.symlink_to(src)
    return f"linked:{status}"


def install_git_hooks(repo_root: Path) -> None:
    hooks_dir = repo_root / ".git/hooks"
    if not hooks_dir.is_dir():
        return
    hook_specs = {
        "pre-commit": f'#!/usr/bin/env bash\nset -euo pipefail\nexport DEV_WORKFLOW_REPO="{repo_root}"\nexec python3 -m flywheel.privacy --staged\n',
        "commit-msg": f'#!/usr/bin/env bash\nset -euo pipefail\nexport DEV_WORKFLOW_REPO="{repo_root}"\nexec python3 -m flywheel.privacy --commit-msg "$1"\n',
        "pre-push": f'#!/usr/bin/env bash\nset -euo pipefail\nexport DEV_WORKFLOW_REPO="{repo_root}"\nexec python3 -m flywheel.privacy --pre-push HEAD\n',
    }
    for name, body in hook_specs.items():
        hp = hooks_dir / name
        hp.write_text(body, encoding="utf-8")
        hp.chmod(hp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def run_install(
    *,
    apply: bool = False,
    force_replace: bool = False,
    profile: str = "all",
    repo_root: Path = REPO_ROOT,
    home: Path = HOME,
    state_file: Path = STATE_FILE,
) -> Tuple[int, List[str]]:
    manifest = load_manifest(repo_root)
    state = load_state(state_file)
    report: List[str] = []
    errors = 0

    selected_skills = (
        set(manifest.get("profiles", {}).get(profile, []))
        if profile != "all"
        else set(manifest["skills"].keys())
    )

    # 1. Skills symlinks
    for name, cfg in manifest["skills"].items():
        if name not in selected_skills:
            continue
        src = repo_root / cfg["source"]
        if not src.exists():
            report.append(f"[ERROR] missing source skill: {src}")
            errors += 1
            continue
        for rel_target in cfg["targets"]:
            dst = home / rel_target
            st = _link_status(src, dst)
            if not apply:
                report.append(f"[skill] {name} -> ~/{rel_target}: {st}")
            else:
                res = _apply_symlink(src, dst, force=force_replace)
                if res.startswith("blocked_"):
                    errors += 1
                report.append(f"[skill] {name} -> ~/{rel_target}: {res}")

    # 2. Tools & CLI bin links
    for name, cfg in manifest.get("tools", {}).items():
        src = repo_root / cfg["source"]
        dst = home / cfg["target"]
        st = _link_status(src, dst)
        if not apply:
            report.append(f"[tool] {name} -> ~/{cfg['target']}: {st}")
        else:
            res = _apply_symlink(src, dst, force=force_replace)
            if res.startswith("blocked_"):
                errors += 1
            report.append(f"[tool] {name} -> ~/{cfg['target']}: {res}")
        bin_cfg = cfg.get("bin_link")
        if bin_cfg:
            bsrc = repo_root / bin_cfg["source"]
            bdst = home / bin_cfg["target"]
            bst = _link_status(bsrc, bdst)
            if not apply:
                report.append(f"[bin] {name} -> ~/{bin_cfg['target']}: {bst}")
            else:
                res = _apply_symlink(bsrc, bdst, force=True)
                report.append(f"[bin] {name} -> ~/{bin_cfg['target']}: {res}")

    # 3. dev-flywheel CLI wrapper in ~/.local/bin/dev-flywheel
    cli_entry = repo_root / "flywheel/cli.py"
    bin_fw = home / ".local/bin/dev-flywheel"
    if cli_entry.exists():
        if not apply:
            report.append(f"[bin] dev-flywheel -> ~/.local/bin/dev-flywheel: {_link_status(cli_entry, bin_fw)}")
        else:
            cli_entry.chmod(cli_entry.stat().st_mode | stat.S_IXUSR)
            report.append(f"[bin] dev-flywheel -> ~/.local/bin/dev-flywheel: {_apply_symlink(cli_entry, bin_fw, force=True)}")

    # 4. AGENTS.md safe hash-guarded composition (never clobber Mode B hand edits)
    rules_sha: Dict[str, str] = state.setdefault("rules_sha", {})
    for harness, rcfg in manifest.get("rules", {}).items():
        dst = home / rcfg["target"]
        desired = compose_rules(rcfg, repo_root, home)
        desired_sha = sha256_bytes(desired)
        actual_sha = sha256_bytes(dst.read_bytes()) if dst.exists() else None
        recorded_sha = rules_sha.get(harness)

        if actual_sha == desired_sha:
            status = "ok"
            if apply and recorded_sha != desired_sha:
                rules_sha[harness] = desired_sha
        elif actual_sha is None or recorded_sha == actual_sha or force_replace:
            status = "update" if apply else "would_update"
            if apply:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(desired)
                rules_sha[harness] = desired_sha
        else:
            status = "blocked_hand_edited"
            errors += 1
        report.append(f"[rules] {harness} -> ~/{rcfg['target']}: {status}")

    if apply:
        install_git_hooks(repo_root)
        save_state(state, state_file)
    return (1 if errors else 0), report


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install and verify agent-dev-workflow symlinks and rules.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Dry-run status check")
    group.add_argument("--apply", action="store_true", help="Apply symlinks, rules, and git hooks")
    group.add_argument("--doctor", action="store_true", help="Verify all links, hooks, and privacy gate")
    parser.add_argument("--force-replace", action="store_true", help="Replace existing non-symlink dirs/files (initial migration)")
    parser.add_argument("--profile", default="all", choices=("all", "design", "delivery", "qa", "flywheel", "extras"), help="Install subset profile")
    args = parser.parse_args(argv)

    rc, lines = run_install(apply=args.apply, force_replace=args.force_replace, profile=args.profile)
    for line in lines:
        print(line)
    if args.doctor:
        hooks = [REPO_ROOT / ".git/hooks" / h for h in ("pre-commit", "commit-msg", "pre-push")]
        missing_hooks = [h.name for h in hooks if not (h.exists() and os.access(h, os.X_OK))]
        if missing_hooks:
            print(f"[doctor] missing executable git hooks: {missing_hooks}")
            return 1
        bad = [l for l in lines if not l.endswith(": ok")]
        if bad:
            print(f"[doctor] drift detected ({len(bad)} items)")
            return 1
        print("[doctor] ALL OK")
        return 0
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
