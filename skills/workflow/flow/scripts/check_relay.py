#!/usr/bin/env python3
"""Read-only relay checkpoint verifier for /flow deliver.

Reports objective boolean facts about an exited orchestrator relay window so
the outer controller never falls into a stale CONTINUE after a failed run.
Does NOT perform routing or mutate any file/ledger.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

FIELD_STATUS_RE = re.compile(r"\*\*状态\*\*[：:]\s*`([^`]+)`")
FIELD_CKPT_RE = re.compile(r"\*\*checkpoint\*\*[：:]\s*`([^`]+)`", re.I)
FIELD_RELAY_RE = re.compile(r"\*\*relay_id\*\*[：:]\s*`([^`]+)`", re.I)
FIELD_SHA_RE = re.compile(r"\*\*已合入\s*SHA\*\*[：:]\s*`([^`]+)`", re.I)


def _git(repo: Path, args: list[str]) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _parse_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False}
    text = path.read_text(encoding="utf-8", errors="replace")
    m_status = FIELD_STATUS_RE.search(text)
    m_ckpt = FIELD_CKPT_RE.search(text)
    m_relay = FIELD_RELAY_RE.search(text)
    m_sha = FIELD_SHA_RE.search(text)
    return {
        "exists": True,
        "status": m_status.group(1).strip() if m_status else None,
        "checkpoint": m_ckpt.group(1).strip().upper() if m_ckpt else None,
        "relay_id": m_relay.group(1).strip() if m_relay else None,
        "merged_sha": m_sha.group(1).strip() if m_sha else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify exited relay meta.json and STATE.md (read-only)")
    parser.add_argument("--meta", required=True, help="Path to run_agy.sh meta.json")
    parser.add_argument("--state", required=True, help="Path to <orch_dir>/STATE.md")
    parser.add_argument("--relay-id", required=True, help="Expected relay_id for this invocation")
    parser.add_argument("--repo", default=None, help="Optional Git repo path for HEAD/dirty check")
    parser.add_argument("--prev-head", default=None, help="Optional HEAD SHA before this relay started")
    args = parser.parse_args()

    meta_path = Path(args.meta).expanduser()
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))

    wrapper_exit = meta.get("exit")
    failure_kind = meta.get("failure_kind") or ("missing_meta" if not meta else "unknown")
    wrapper_ok = wrapper_exit == 0 and failure_kind == "ok"

    state = _parse_state(Path(args.state).expanduser())
    ckpt_final = state.get("checkpoint") == "FINAL"
    relay_match = state.get("relay_id") == args.relay_id
    state_status = state.get("status")
    state_fresh = bool(state.get("exists")) and ckpt_final and relay_match

    # A stale CONTINUE must never be trusted after a non-zero exit or mismatched relay_id/checkpoint.
    stale_continue = (state_status == "CONTINUE") and (not wrapper_ok or not state_fresh)
    safe_to_trust_state = state_fresh and (wrapper_ok or state_status in ("FUSE", "BLOCKED"))

    git_info: dict[str, Any] = {}
    if args.repo:
        repo = Path(args.repo).expanduser()
        head = _git(repo, ["rev-parse", "HEAD"])
        porcelain = _git(repo, ["status", "--porcelain"])
        dirty_count = len([ln for ln in porcelain.splitlines() if ln.strip()])
        head_advanced = bool(args.prev_head and head and head != args.prev_head)
        git_info = {
            "head": head or None,
            "dirty_files_count": dirty_count,
            "head_advanced": head_advanced,
        }

    print(json.dumps({
        "wrapper_exit": wrapper_exit,
        "failure_kind": failure_kind,
        "wrapper_ok": wrapper_ok,
        "state_exists": bool(state.get("exists")),
        "state_status": state_status,
        "checkpoint": state.get("checkpoint"),
        "state_relay_id": state.get("relay_id"),
        "merged_sha": state.get("merged_sha"),
        "checkpoint_is_final": ckpt_final,
        "relay_id_match": relay_match,
        "stale_continue": stale_continue,
        "safe_to_trust_state": safe_to_trust_state,
        **git_info,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
