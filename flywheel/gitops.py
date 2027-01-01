"""Isolated worktree patch builder, GitHub PR lifecycle, safe Mode-B-preserving sync, and revert."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from flywheel.config import AppConfig
from flywheel.evaluate import EvalResult
from flywheel.privacy import redact_text, scan_staged, scan_text
from flywheel.state import StateStore, now_iso
import install as installer

SGT = timezone(timedelta(hours=8))
PROTECTED_PATHS = frozenset({"flywheel/privacy.py", ".git"})
SKILL_BYTE_BUDGET = 12_288
SKILL_LINE_BUDGET = 120


@dataclass(frozen=True)
class PatchResult:
    ok: bool
    status: str  # pr_open | blocked | error
    branch: str = ""
    pr_number: int = 0
    pr_url: str = ""
    base_sha: str = ""
    patch_hash: str = ""
    diff_stat: str = ""
    detail: str = ""


@dataclass(frozen=True)
class SyncResult:
    status: str  # up_to_date | synced | blocked_dirty | blocked_diverged | error
    synced_sha: str = ""
    merged_proposals: Tuple[str, ...] = ()
    detail: str = ""


def _run(cmd: Sequence[str], *, cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)


def _safe_rel_path(wt: Path, rel: str) -> Optional[Path]:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return None
    if rel in PROTECTED_PATHS or ".git" in p.parts:
        return None
    full = (wt / p).resolve()
    try:
        full.relative_to(wt.resolve())
    except ValueError:
        return None
    return full


def _apply_patch_in_worktree(wt: Path, ev: EvalResult) -> Tuple[bool, str]:
    for edit in ev.edits:
        target = _safe_rel_path(wt, edit["path"])
        if not target or not target.is_file():
            return False, f"invalid_or_missing_edit_target:{edit['path']}"
        before = target.read_text(encoding="utf-8")
        if edit["find"] not in before:
            return False, f"find_snippet_not_found:{edit['path']}"
        after = before.replace(edit["find"], edit["replace"], 1)

        # Enforce net-zero byte budget on bloated >12KB / >120L SKILL.md files
        if target.name == "SKILL.md":
            b_bytes, b_lines = len(before.encode("utf-8")), len(before.splitlines())
            a_bytes = len(after.encode("utf-8"))
            if (b_bytes > SKILL_BYTE_BUDGET or b_lines > SKILL_LINE_BUDGET) and a_bytes > b_bytes:
                return False, f"skill_budget_exceeded:{edit['path']}({b_bytes}B->{a_bytes}B)"
        target.write_text(after, encoding="utf-8")

    for nf in ev.new_files:
        target = _safe_rel_path(wt, nf["path"])
        if not target:
            return False, f"invalid_new_file_path:{nf['path']}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(nf["content"], encoding="utf-8")
    return True, "ok"


def _build_pr_body(proposal_id: str, ev: EvalResult, diff_stat: str) -> str:
    body = "\n".join([
        f"## {proposal_id} · `{ev.target}` ({ev.fix_layer})",
        "",
        f"- **摘要**：{redact_text(ev.summary, 280)}",
        f"- **根因**：`{ev.root_cause}`（置信度：`{ev.confidence}`）",
        f"- **改进假设**：{redact_text(ev.hypothesis, 240)}",
        f"- **反向钟摆风险**：{redact_text(ev.counter_risk, 240)}",
        f"- **Watch 验收**：主指标 `{redact_text(ev.primary_metric, 120)}` ｜ 反向约束 `{redact_text(ev.guardrail_metric, 120)}`",
        "",
        "### Diff 概览",
        "```text",
        diff_stat or "(no stat)",
        "```",
        "",
        f"本地查看脱敏前原始证据：`dev-flywheel show {proposal_id}`",
    ])
    return body


def _resolve_verified_origin_main(repo: Path, *, fetch: bool) -> Tuple[bool, str, str]:
    """Fetch (when requested) and resolve verified refs/remotes/origin/main commit SHA."""
    if fetch:
        f_res = _run(["git", "fetch", "origin", "main"], cwd=repo, timeout=45)
        if f_res.returncode != 0:
            return False, "", f"fetch_origin_main_failed:{f_res.stderr[:200]}"
    rev = _run(["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"], cwd=repo)
    sha = rev.stdout.strip()
    if rev.returncode != 0 or not sha:
        return False, "", f"origin_main_unverified:{rev.stderr[:200]}"
    return True, sha, ""


def create_proposal_pr(
    cfg: AppConfig,
    proposal_id: str,
    ev: EvalResult,
    *,
    dry_run: bool = False,
) -> PatchResult:
    """Apply evaluator patch in an isolated worktree pinned to verified origin/main, run tests + privacy gate, push & open GitHub PR."""
    repo = cfg.repo_root
    ok_base, base_sha, base_err = _resolve_verified_origin_main(repo, fetch=not dry_run)
    if not ok_base:
        return PatchResult(ok=False, status="blocked", detail=base_err)
    branch = f"flywheel/{proposal_id.lower()}-{ev.root_cause[:28]}"
    tmp_parent: Optional[Path] = None
    if dry_run:
        wt_root = cfg.state_dir / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        tmp_parent = Path(tempfile.mkdtemp(prefix=f"dryrun-{proposal_id}-", dir=str(wt_root)))
        wt = tmp_parent / "wt"
        add_cmd = ["git", "worktree", "add", "--detach", str(wt), base_sha]
    else:
        wt = cfg.state_dir / "worktrees" / proposal_id
        if wt.exists():
            _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo)
            shutil.rmtree(wt, ignore_errors=True)
        add_cmd = ["git", "worktree", "add", "-B", branch, str(wt), base_sha]
    add_res = _run(add_cmd, cwd=repo)
    if add_res.returncode != 0:
        if tmp_parent is not None:
            shutil.rmtree(tmp_parent, ignore_errors=True)
        return PatchResult(ok=False, status="error", base_sha=base_sha, detail=add_res.stderr[:240])

    try:
        ok, msg = _apply_patch_in_worktree(wt, ev)
        if not ok:
            return PatchResult(ok=False, status="blocked", branch=branch, base_sha=base_sha, detail=msg)

        # Deterministic verification inside isolated worktree
        test_res = _run(["python3", "-m", "unittest", "discover", "-s", "tests"], cwd=wt, timeout=90)
        if test_res.returncode != 0:
            return PatchResult(ok=False, status="blocked", branch=branch, base_sha=base_sha, detail=f"tests_failed:{(test_res.stderr or test_res.stdout)[-300:]}")

        _run(["git", "add", "-A"], cwd=wt)
        diff_out = _run(["git", "diff", "--cached"], cwd=wt).stdout
        if not diff_out.strip():
            return PatchResult(ok=False, status="blocked", branch=branch, base_sha=base_sha, detail="empty_diff")
        diff_stat = _run(["git", "diff", "--cached", "--stat"], cwd=wt).stdout.strip()
        patch_hash = hashlib.sha256(diff_out.encode("utf-8")).hexdigest()[:16]

        # Privacy gate on staged blobs + commit message + PR body
        staged_hits = scan_staged(wt)
        if staged_hits:
            return PatchResult(ok=False, status="blocked", branch=branch, base_sha=base_sha, detail=f"privacy_staged:{staged_hits[0].rule}")

        commit_msg = f"fix({ev.target or 'workflow'}): {redact_text(ev.summary or ev.root_cause, 72)}\n\nFlywheel-Proposal: {proposal_id}\n"
        msg_hits = scan_text(commit_msg, path="COMMIT_MSG", check_commit_rules=True)
        pr_body = _build_pr_body(proposal_id, ev, diff_stat)
        body_hits = scan_text(pr_body, path="PR_BODY", check_commit_rules=True)
        if msg_hits or body_hits:
            hit = (msg_hits + body_hits)[0]
            return PatchResult(ok=False, status="blocked", branch=branch, base_sha=base_sha, detail=f"privacy_meta:{hit.rule}")

        if dry_run:
            return PatchResult(ok=True, status="pr_open", branch=branch, base_sha=base_sha, patch_hash=patch_hash, diff_stat=diff_stat, detail="dry_run")

        c_res = _run(["git", "commit", "--no-verify", "-m", commit_msg], cwd=wt)
        if c_res.returncode != 0:
            return PatchResult(ok=False, status="error", branch=branch, base_sha=base_sha, detail=c_res.stderr[:240])

        p_res = _run(["git", "push", "-u", "origin", branch], cwd=wt, timeout=60)
        if p_res.returncode != 0:
            return PatchResult(ok=False, status="error", branch=branch, base_sha=base_sha, detail=p_res.stderr[:240])

        pr_title = f"[{proposal_id}] {ev.target}: {redact_text(ev.summary or ev.root_cause, 70)}"
        gh_res = _run(
            ["gh", "pr", "create", "--base", "main", "--head", branch, "--title", pr_title, "--body", pr_body],
            cwd=wt,
            timeout=60,
        )
        if gh_res.returncode != 0:
            return PatchResult(ok=False, status="error", branch=branch, base_sha=base_sha, detail=gh_res.stderr[:240])

        pr_url = gh_res.stdout.strip().splitlines()[-1].strip()
        pr_num = int(pr_url.rstrip("/").split("/")[-1]) if pr_url.rstrip("/").split("/")[-1].isdigit() else 0
        return PatchResult(
            ok=True,
            status="pr_open",
            branch=branch,
            pr_number=pr_num,
            pr_url=pr_url,
            base_sha=base_sha,
            patch_hash=patch_hash,
            diff_stat=diff_stat,
        )
    finally:
        _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo)
        if tmp_parent is not None:
            shutil.rmtree(tmp_parent, ignore_errors=True)


def sync_from_origin(cfg: AppConfig, store: StateStore, *, dry_run: bool = False) -> SyncResult:
    """Safely poll merged PRs and ff-only sync ~/agent-dev-workflow without EVER clobbering Mode B edits."""
    repo = cfg.repo_root
    if dry_run:
        head_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
        return SyncResult(status="dry_run_skipped", synced_sha=head_sha, detail="dry_run")
    newly_merged: List[str] = []

    # 1. Reconcile open PRs on GitHub
    for prop in store.list_proposals(status="pr_open", limit=20):
        pr_num = prop.get("pr_number") or 0
        if not pr_num:
            continue
        res = _run(["gh", "pr", "view", str(pr_num), "--json", "state,mergeCommit"], cwd=repo, timeout=30)
        if res.returncode != 0:
            continue
        try:
            info = json.loads(res.stdout)
        except json.JSONDecodeError:
            continue
        state = str(info.get("state") or "").upper()
        if state == "MERGED":
            msha = str((info.get("mergeCommit") or {}).get("oid") or "")
            prop["status"] = "merged"
            prop["merged_sha"] = msha
            store.upsert_proposal(prop)
            newly_merged.append(prop["id"])
        elif state == "CLOSED":
            prop["status"] = "rejected"
            prop["cooldown_until"] = (datetime.now(SGT) + timedelta(days=cfg.cooldown_days)).isoformat(timespec="seconds")
            store.upsert_proposal(prop)

    # 2. Fetch origin/main
    f_res = _run(["git", "fetch", "origin", "main"], cwd=repo, timeout=45)
    if f_res.returncode != 0:
        return SyncResult(status="error", detail=f_res.stderr[:200], merged_proposals=tuple(newly_merged))

    head_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    origin_sha = _run(["git", "rev-parse", "origin/main"], cwd=repo).stdout.strip()
    if head_sha == origin_sha:
        _register_watches_for_synced(cfg, store, head_sha)
        return SyncResult(status="up_to_date", synced_sha=head_sha, merged_proposals=tuple(newly_merged))

    # 3. Mode B Zero-Overwrite Guard: refuse if ANY dirty/untracked file exists
    st_out = _run(["git", "status", "--porcelain"], cwd=repo).stdout.strip()
    if st_out:
        return SyncResult(
            status="blocked_dirty",
            synced_sha=head_sha,
            merged_proposals=tuple(newly_merged),
            detail=f"uncommitted Mode B files: {len(st_out.splitlines())}",
        )

    # 4. Ancestor check before ff-only merge
    anc = _run(["git", "merge-base", "--is-ancestor", "HEAD", "origin/main"], cwd=repo)
    if anc.returncode != 0:
        return SyncResult(status="blocked_diverged", synced_sha=head_sha, merged_proposals=tuple(newly_merged), detail="local_branch_diverged")

    m_res = _run(["git", "merge", "--ff-only", "--no-overwrite-ignore", "origin/main"], cwd=repo)
    if m_res.returncode != 0:
        return SyncResult(status="error", synced_sha=head_sha, merged_proposals=tuple(newly_merged), detail=m_res.stderr[:200])

    new_sha = _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    installer.run_install(apply=True, force_replace=False, repo_root=repo)
    _register_watches_for_synced(cfg, store, new_sha)
    return SyncResult(status="synced", synced_sha=new_sha, merged_proposals=tuple(newly_merged))


def _register_watches_for_synced(cfg: AppConfig, store: StateStore, head_sha: str) -> None:
    """Mark merged proposals as locally synced and activate Watch entries once deployed."""
    deadline = (datetime.now(SGT) + timedelta(days=cfg.watch_days)).isoformat(timespec="seconds")
    for prop in store.list_proposals(status="merged", limit=30):
        if prop.get("synced_sha"):
            continue
        prop["synced_sha"] = head_sha
        store.upsert_proposal(prop)
        store.upsert_watch({
            "proposal_id": prop["id"],
            "target": prop["target"],
            "effective_sha": head_sha,
            "baseline": {"registered_at": now_iso()},
            "criteria": {"root_cause": prop["root_cause"], "hypothesis": prop["hypothesis"]},
            "required_samples": cfg.watch_samples,
            "observations": [],
            "deadline": deadline,
            "status": "watching",
            "verdict": {},
        })


def create_revert_pr(cfg: AppConfig, store: StateStore, proposal_id: str, *, dry_run: bool = False) -> PatchResult:
    """Create a safe GitHub Revert PR for a merged proposal without mutating ~/agent-dev-workflow."""
    prop = store.get_proposal(proposal_id)
    if not prop or not prop.get("merged_sha"):
        return PatchResult(ok=False, status="error", detail=f"proposal_not_merged:{proposal_id}")

    repo = cfg.repo_root
    ok_base, origin_sha, base_err = _resolve_verified_origin_main(repo, fetch=not dry_run)
    if not ok_base:
        return PatchResult(ok=False, status="error", detail=base_err)
    msha = prop["merged_sha"]
    branch = f"flywheel/revert-{proposal_id.lower()}"
    tmp_parent: Optional[Path] = None
    if dry_run:
        wt_root = cfg.state_dir / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        tmp_parent = Path(tempfile.mkdtemp(prefix=f"dryrun-revert-{proposal_id}-", dir=str(wt_root)))
        wt = tmp_parent / "wt"
        add_cmd = ["git", "worktree", "add", "--detach", str(wt), origin_sha]
    else:
        wt = cfg.state_dir / "worktrees" / f"revert-{proposal_id}"
        if wt.exists():
            _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo)
            shutil.rmtree(wt, ignore_errors=True)
        add_cmd = ["git", "worktree", "add", "-B", branch, str(wt), origin_sha]
    add_res = _run(add_cmd, cwd=repo)
    if add_res.returncode != 0:
        if tmp_parent is not None:
            shutil.rmtree(tmp_parent, ignore_errors=True)
        return PatchResult(ok=False, status="error", detail=add_res.stderr[:240])

    try:
        # Handle both regular and merge commits
        parents = _run(["git", "rev-list", "--parents", "-n", "1", msha], cwd=wt).stdout.strip().split()
        rev_cmd = ["git", "revert", "--no-edit", "-m", "1", msha] if len(parents) > 2 else ["git", "revert", "--no-edit", msha]
        rv = _run(rev_cmd, cwd=wt)
        if rv.returncode != 0:
            return PatchResult(ok=False, status="error", branch=branch, detail=rv.stderr[:240])
        if dry_run:
            return PatchResult(ok=True, status="pr_open", branch=branch, detail="dry_run_revert_ok")

        p_res = _run(["git", "push", "-u", "origin", branch], cwd=wt, timeout=60)
        if p_res.returncode != 0:
            return PatchResult(ok=False, status="error", branch=branch, detail=p_res.stderr[:240])
        gh_res = _run(
            [
                "gh", "pr", "create", "--base", "main", "--head", branch,
                "--title", f"[REVERT {proposal_id}] Revert {prop['target']} ({msha[:8]})",
                "--body", f"Revert merged proposal `{proposal_id}` (`{msha[:8]}`) due to regression or user request.",
            ],
            cwd=wt,
            timeout=60,
        )
        if gh_res.returncode != 0:
            return PatchResult(ok=False, status="error", branch=branch, detail=gh_res.stderr[:240])
        pr_url = gh_res.stdout.strip().splitlines()[-1].strip()
        pr_num = int(pr_url.rstrip("/").split("/")[-1]) if pr_url.rstrip("/").split("/")[-1].isdigit() else 0
        return PatchResult(ok=True, status="pr_open", branch=branch, pr_number=pr_num, pr_url=pr_url)
    finally:
        _run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo)
        if tmp_parent is not None:
            shutil.rmtree(tmp_parent, ignore_errors=True)
