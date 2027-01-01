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
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
EMPTY_SHA_VALUES = frozenset({"", "-", "none", "null", "n/a"})


def _git(repo: Path, args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "git command timed out"
    except OSError as exc:
        return -1, "", str(exc)


def _resolve_commit_sha(repo: Path, rev: str) -> tuple[bool, str | None, str]:
    rc, out, err = _git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"])
    if rc == 0 and out:
        return True, out, ""
    return False, None, err or f"cannot resolve commit {rev!r}"


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> tuple[bool | None, str]:
    rc, _, err = _git(repo, ["merge-base", "--is-ancestor", ancestor, descendant])
    if rc == 0:
        return True, ""
    if rc == 1:
        return False, ""
    return None, err or f"merge-base failed (rc={rc})"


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
    parser.add_argument(
        "--allow-no-code-progress",
        action="store_true",
        help="Explicitly trust DONE/CONTINUE when HEAD did not advance (after verifying non-code progress separately)",
    )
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

    trust_blockers: list[str] = []
    if not state_fresh:
        trust_blockers.append("state_not_fresh")
    if not (wrapper_ok or state_status in ("FUSE", "BLOCKED")):
        trust_blockers.append("wrapper_not_ok")

    git_info: dict[str, Any] = {}
    if args.repo:
        repo = Path(args.repo).expanduser()
        git_errors: list[str] = []
        git_ok = True
        head_full: str | None = None
        dirty_count: int | None = None
        prev_head_full: str | None = None
        prev_head_is_ancestor: bool | None = None
        head_advanced: bool | None = None
        merged_sha_full: str | None = None
        merged_sha_matches_head: bool | None = None
        merged_sha_is_ancestor: bool | None = None
        requires_non_code_progress_check = False

        if not repo.is_dir():
            git_ok = False
            git_errors.append(f"repo_not_found:{repo}")
        else:
            ok_head, head_full, err_head = _resolve_commit_sha(repo, "HEAD")
            if not ok_head:
                git_ok = False
                git_errors.append(f"head_resolve_failed:{err_head}")

            rc_st, porcelain, err_st = _git(repo, ["status", "--porcelain"])
            if rc_st != 0:
                git_ok = False
                dirty_count = None
                git_errors.append(f"status_failed:{err_st or rc_st}")
            else:
                dirty_count = len([ln for ln in porcelain.splitlines() if ln.strip()])

            if args.prev_head:
                raw_prev = args.prev_head.strip()
                if not HEX_SHA_RE.fullmatch(raw_prev):
                    git_ok = False
                    git_errors.append(f"prev_head_not_hex_sha:{raw_prev}")
                    trust_blockers.append("prev_head_not_hex_sha")
                else:
                    ok_prev, prev_head_full, err_prev = _resolve_commit_sha(repo, raw_prev)
                    if not ok_prev:
                        git_ok = False
                        git_errors.append(f"prev_head_resolve_failed:{err_prev}")
                    elif head_full:
                        anc, err_anc = _is_ancestor(repo, prev_head_full, head_full)
                        if anc is None:
                            git_ok = False
                            git_errors.append(f"prev_head_ancestry_failed:{err_anc}")
                        else:
                            prev_head_is_ancestor = anc
                            head_advanced = (head_full != prev_head_full) and anc
                            if not anc:
                                trust_blockers.append("prev_head_not_ancestor_of_head")

            raw_merged = (state.get("merged_sha") or "").strip()
            has_merged_sha = raw_merged.lower() not in EMPTY_SHA_VALUES
            if has_merged_sha and head_full:
                if not HEX_SHA_RE.fullmatch(raw_merged):
                    merged_sha_matches_head = False
                    merged_sha_is_ancestor = False
                    git_errors.append(f"merged_sha_not_hex_sha:{raw_merged}")
                    if state_status in ("DONE", "CONTINUE"):
                        trust_blockers.append("merged_sha_not_hex_sha")
                else:
                    ok_m, merged_sha_full, err_m = _resolve_commit_sha(repo, raw_merged)
                    if not ok_m:
                        merged_sha_matches_head = False
                        merged_sha_is_ancestor = False
                        git_errors.append(f"merged_sha_resolve_failed:{err_m}")
                        if state_status in ("DONE", "CONTINUE"):
                            trust_blockers.append("merged_sha_unresolvable")
                    else:
                        merged_sha_matches_head = merged_sha_full == head_full
                        anc_m, err_anc_m = _is_ancestor(repo, merged_sha_full, head_full)
                        if anc_m is None:
                            git_ok = False
                            git_errors.append(f"merged_sha_ancestry_failed:{err_anc_m}")
                        else:
                            merged_sha_is_ancestor = anc_m
                        if not merged_sha_matches_head and state_status in ("DONE", "CONTINUE"):
                            if merged_sha_is_ancestor:
                                trust_blockers.append("merged_sha_lags_head")
                            else:
                                trust_blockers.append("merged_sha_diverged_from_head")
            elif not has_merged_sha and head_full and state_status == "DONE":
                merged_sha_matches_head = False
                trust_blockers.append("done_missing_merged_sha")
            elif not has_merged_sha and head_full and state_status == "CONTINUE" and head_advanced is True:
                merged_sha_matches_head = False
                trust_blockers.append("continue_missing_merged_sha_after_head_advance")

            if state_status in ("DONE", "CONTINUE") and head_advanced is False:
                requires_non_code_progress_check = True
                if not args.allow_no_code_progress:
                    trust_blockers.append("no_code_progress_requires_verification")

        if not git_ok:
            trust_blockers.append("git_check_failed")

        git_info = {
            "git_ok": git_ok,
            "git_errors": git_errors,
            "head": head_full,
            "dirty_files_count": dirty_count,
            "prev_head_resolved": prev_head_full,
            "prev_head_is_ancestor": prev_head_is_ancestor,
            "head_advanced": head_advanced,
            "merged_sha_resolved": merged_sha_full,
            "merged_sha_matches_head": merged_sha_matches_head,
            "merged_sha_is_ancestor": merged_sha_is_ancestor,
            "requires_non_code_progress_check": requires_non_code_progress_check,
        }

    # A stale CONTINUE must never be trusted after a non-zero exit, mismatched relay_id/checkpoint, or git inconsistency.
    safe_to_trust_state = len(trust_blockers) == 0
    stale_continue = (state_status == "CONTINUE") and (not safe_to_trust_state)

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
        "trust_blockers": trust_blockers,
        **git_info,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
