#!/usr/bin/env python3
"""Unified CLI entry point for dev-flywheel (daily tick, weekly digest, dossier, sync, revert, launchd)."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from flywheel.config import AppConfig, HOME, ensure_state_dirs, load_config
from flywheel.evaluate import CodexIsolatedEvaluator, EvalResult
from flywheel.gitops import create_proposal_pr, create_revert_pr, sync_from_origin
from flywheel.notify import (
    MAX_CARD_BYTES,
    append_wiki_weekly_log,
    build_pr_card,
    build_status_card,
    send_personal_card,
)
from flywheel.privacy import redact_text
from flywheel.scan import check_dirty_repo, query_orch_telemetry, render_dossier, scan_incremental
from flywheel.state import StateStore, now_iso, parse_iso_utc
from flywheel.watch import build_weekly_digest, evaluate_watches
import install as installer

SGT = timezone(timedelta(hours=8))
EVENT_STATUS_STYLE: Dict[str, Tuple[str, str]] = {
    "info": ("blue", "INFO"),
    "ok": ("green", "OK"),
    "warn": ("orange", "WARN"),
    "error": ("red", "ERROR"),
}
HIGH_SIGNAL_FLAGS = frozenset({
    "shared_branch_ci_violation",
    "review_baseline_pollution",
    "sandbox_write_conflict",
    "output_bloat_or_heavy_review",
    "repeated_user_pushback",
})


def _acquire_lock(lock_path: Path, wait_sec: float = 0.0):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("w")
    deadline = time.monotonic() + max(0.0, wait_sec)
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.monotonic() >= deadline:
                fh.close()
                return None
            time.sleep(0.25)


def _ts_gt(ts_a: str, ts_b: str) -> bool:
    dt_a = parse_iso_utc(ts_a)
    dt_b = parse_iso_utc(ts_b)
    if dt_a is not None and dt_b is not None:
        return dt_a > dt_b
    return bool(ts_a and ts_b and ts_a > ts_b)


def _daily_fingerprint(run: Dict) -> str:
    """Proposal deduplication fingerprint (groups recurring pattern across sessions)."""
    sig = json.loads(run["signals_json"] or "{}")
    return hashlib.sha256(
        f"{run['stage']}:{','.join(sig.get('core_skills', []))}:{','.join(sig.get('flags', []))}".encode()
    ).hexdigest()[:16]


def _daily_retry_key(run: Dict) -> str:
    """Per-session, per-cursor retry key so exhaustion never blocks unrelated sessions or new steps."""
    max_step = int(json.loads(run.get("cursor_json") or "{}").get("max_step") or 0)
    return f"{run['source']}:{run['source_id']}:{max_step}"


def _merge_dry_run_runs(db_runs: List[Dict], scanned_records: List[Dict]) -> List[Dict]:
    """Overlay in-memory dry-run scanned transcripts onto DB runs without writing SQLite."""
    by_key: Dict[Tuple[str, str], Dict] = {
        (str(r["source"]), str(r["source_id"])): dict(r) for r in db_runs
    }
    for rec in scanned_records:
        key = (str(rec["source"]), str(rec["source_id"]))
        prev = by_key.get(key)
        if prev is None:
            if rec.get("origin") == "combat":
                by_key[key] = dict(rec)
            continue
        if prev.get("origin") == "evaluation" or rec.get("origin") == "evaluation":
            by_key.pop(key, None)
            continue
        new_max = int(json.loads(rec.get("cursor_json") or "{}").get("max_step") or 0)
        prev_eval_cursor = int(prev.get("evaluated_cursor") or 0)
        merged = dict(rec)
        merged["evaluated_cursor"] = prev_eval_cursor
        if prev.get("status") in ("evaluated", "failed_exhausted") and new_max <= prev_eval_cursor:
            merged["status"] = prev["status"]
        by_key[key] = merged
    return sorted(by_key.values(), key=lambda r: str(r.get("ended_at") or ""), reverse=True)


def _safe_evaluate(evaluator: CodexIsolatedEvaluator, dossier: str) -> EvalResult:
    try:
        return evaluator.evaluate(dossier)
    except Exception as exc:
        return EvalResult(
            ok=False,
            failure_kind="evaluator_exception",
            raw_error=f"{type(exc).__name__}:{exc}"[:400],
        )


def _pick_candidates(
    store: StateStore,
    cfg: AppConfig,
    *,
    runs_override: Optional[List[Dict]] = None,
) -> List[Dict]:
    """Select settled high-signal combat runs that have not yet been evaluated."""
    settle_cutoff = (datetime.now(SGT) - timedelta(minutes=cfg.idle_settle_minutes)).isoformat(timespec="seconds")
    now = now_iso()
    candidates: List[Dict] = []
    for status in ("scanned", "retry"):
        if runs_override is not None:
            pool = [r for r in runs_override if r.get("status") == status][:100]
        else:
            pool = store.list_runs(status=status, limit=100)
        for r in pool:
            if status == "retry" and r.get("retry_at") and _ts_gt(str(r["retry_at"]), now):
                continue
            if r.get("ended_at") and _ts_gt(str(r["ended_at"]), settle_cutoff):
                continue
            sig = json.loads(r["signals_json"] or "{}")
            flags = set(sig.get("flags") or [])
            if flags & HIGH_SIGNAL_FLAGS:
                candidates.append(r)
            if len(candidates) >= cfg.max_daily_roots:
                return candidates
    return candidates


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
    all_r = store.list_runs(limit=500)
    if args.conv:
        runs = [r for r in all_r if r["source_id"].startswith(args.conv)][:1]
        title = f"Conversation Dossier ({args.conv[:8]})"
    elif args.workflow:
        runs = [r for r in all_r if args.workflow in (r.get("workflow_key") or "")]
        title = f"Workflow Chain Dossier ({args.workflow})"
    elif args.skill:
        runs = [r for r in all_r if args.skill in (json.loads(r["signals_json"] or "{}").get("core_skills") or [])][: args.last]
        title = f"Skill Dossier: {args.skill} (last {len(runs)})"
    else:
        runs = store.list_runs(status="scanned", limit=args.last) or all_r[: args.last]
        title = f"Latest Combat Runs ({len(runs)})"

    print(render_dossier(runs, redact=not args.raw, title=title))
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    cfg = load_config()
    ensure_state_dirs(cfg)
    lock = _acquire_lock(cfg.state_dir / "tick.lock")
    if lock is None:
        print(json.dumps({"skipped": "lock_held"}))
        return 0
    try:
        store = StateStore(cfg.db_path)
        summary: Dict[str, object] = {"mode": args.mode, "dry_run": args.dry_run}

        # 1. Lightweight PR sync (0-Token; skipped in --dry-run to keep dry-run strictly read-only)
        if args.mode == "sync":
            if not store.list_proposals(status="pr_open", limit=1):
                print(json.dumps({"mode": "sync", "skipped": "no_open_prs", "dry_run": args.dry_run}))
                return 0
        if args.dry_run:
            sync_status = "dry_run_skipped"
            summary["sync"] = sync_status
        else:
            sync_res = sync_from_origin(cfg, store)
            sync_status = sync_res.status
            summary["sync"] = sync_status
            if sync_res.status in {"blocked_dirty", "blocked_diverged"} and args.deliver:
                key = f"sync:{sync_res.status}:{sync_res.synced_sha}"
                if store.get_kv("last_sync_alert") != key:
                    card = build_status_card(
                        title="[同步暂停] 本地存在未提交 Mode B 改动",
                        color="orange",
                        tag=sync_res.status,
                        metrics=[("状态", sync_res.status), ("本地 SHA", sync_res.synced_sha[:8]), ("说明", sync_res.detail[:36])],
                        body_md="检测到 `~/agent-dev-workflow` 存在未提交改动或分支分叉，后台已停手保护现场。\n请运行 `dev-flywheel dirty` 查看并手工整理后再 `dev-flywheel sync`。",
                        ref="sync",
                    )
                    ok, _ = send_personal_card(cfg, card, key, dry_run=False)
                    if ok:
                        store.set_kv("last_sync_alert", key)
        if args.mode == "sync":
            print(json.dumps(summary, ensure_ascii=False))
            return 0

        # 2. 0-Token incremental scan (collect in-memory records during --dry-run so planning sees fresh transcripts)
        dry_scanned: List[Dict] = []
        stats = (
            scan_incremental(store, cfg, max_age_days=args.days, dry_run=True, out_records=dry_scanned)
            if args.dry_run
            else scan_incremental(store, cfg, max_age_days=args.days, dry_run=False)
        )
        summary["scan"] = stats.__dict__
        dry_runs: Optional[List[Dict]] = (
            _merge_dry_run_runs(store.list_runs(exclude_ignored=False, limit=None), dry_scanned)
            if args.dry_run
            else None
        )

        # 3. Asynchronous Watch verdicts (read-only in --dry-run; immediate Feishu card on RED)
        settled = (
            evaluate_watches(cfg, store, dry_run=True, runs_override=dry_runs)
            if args.dry_run
            else evaluate_watches(cfg, store, dry_run=False)
        )
        summary["watches_settled"] = settled
        if not args.dry_run:
            for item in settled:
                if item["status"] == "red" and args.deliver:
                    card = build_status_card(
                        title=f"[Watch 红灯] {item['target']} · {item['proposal_id']}",
                        color="red",
                        tag="回归告警",
                        metrics=[("提案", item["proposal_id"]), ("目标", item["target"]), ("复现次数", str(item["verdict"]["recurrences"]))],
                        body_md=f"合入后真实实战中目标问题再次复现。\n如需一键回滚，运行：`dev-flywheel revert {item['proposal_id']}`",
                        ref=item["proposal_id"],
                    )
                    send_personal_card(cfg, card, f"watch-red:{item['proposal_id']}", dry_run=False)

        # 4. Daily isolated evaluation (strictly budget-capped; 0 tokens if no new candidates or --dry-run)
        if args.mode == "daily":
            cands = _pick_candidates(store, cfg, runs_override=dry_runs)
            summary["candidates"] = len(cands)
            created_prs: List[str] = []
            if args.dry_run:
                used_budget = store.get_daily_eval_count()
                remaining_budget = max(0, cfg.max_daily_roots - used_budget)
                planned: List[Dict[str, object]] = []
                for run in cands:
                    sig = json.loads(run["signals_json"] or "{}")
                    fp = _daily_fingerprint(run)
                    retry_key = _daily_retry_key(run)
                    block_reason = store.eval_failure_block_reason("daily", retry_key)
                    if store.active_or_cooling_proposal(fp):
                        action = "skip_active_or_cooling_proposal"
                    elif block_reason:
                        action = f"skip_{block_reason}"
                    elif args.no_eval:
                        action = "skip_no_eval_flag"
                    elif remaining_budget <= 0:
                        action = "skip_daily_eval_budget_exhausted"
                    else:
                        action = "would_evaluate"
                        remaining_budget -= 1
                    planned.append({
                        "source_id": run["source_id"][:8],
                        "stage": run["stage"],
                        "fingerprint": fp,
                        "flags": sig.get("flags") or [],
                        "planned_action": action,
                    })
                summary["planned_evaluations"] = planned
                summary["created_prs"] = created_prs
            elif sync_status in {"blocked_diverged", "error"}:
                summary["skipped_eval"] = f"sync_{sync_status}"
                summary["created_prs"] = created_prs
            elif cands and not args.no_eval:
                evaluator = CodexIsolatedEvaluator(cfg, store)
                skipped_reasons: List[str] = []
                for run in cands:
                    fp = _daily_fingerprint(run)
                    retry_key = _daily_retry_key(run)
                    max_step = json.loads(run["cursor_json"] or "{}").get("max_step", 0)
                    if store.active_or_cooling_proposal(fp):
                        store.mark_run_status(run["source"], run["source_id"], "evaluated", evaluated_cursor=max_step)
                        continue
                    fail_block = store.eval_failure_block_reason("daily", retry_key)
                    if fail_block:
                        skipped_reasons.append(f"{retry_key}:{fail_block}")
                        if fail_block == "eval_retry_exhausted":
                            store.mark_run_status(run["source"], run["source_id"], "failed_exhausted", evaluated_cursor=max_step)
                        continue
                    if store.get_daily_eval_count() >= cfg.max_daily_roots:
                        skipped_reasons.append("daily_eval_budget_exhausted")
                        break

                    dossier = render_dossier([run], redact=True, title=f"Daily Eval ({run['stage']})")
                    store.consume_daily_eval_budget("daily", retry_key)
                    ev = _safe_evaluate(evaluator, dossier)
                    if not ev.ok:
                        fail_rec = store.record_eval_failure(
                            "daily", retry_key, failure_kind=ev.failure_kind, error=ev.raw_error
                        )
                        if fail_rec["exhausted"]:
                            store.mark_run_status(
                                run["source"], run["source_id"], "failed_exhausted", evaluated_cursor=max_step
                            )
                        else:
                            store.mark_run_status(
                                run["source"],
                                run["source_id"],
                                "retry",
                                retry_at=fail_rec["cooldown_until"],
                                snapshot_cursor=max_step,
                            )
                        continue
                    store.clear_eval_failure("daily", retry_key)
                    if ev.decision == "propose":
                        pid = store.next_proposal_id()
                        pr = create_proposal_pr(cfg, pid, ev, dry_run=False)
                        store.upsert_proposal({
                            "id": pid, "fingerprint": fp, "run_ids": [run["source_id"]],
                            "target": ev.target, "root_cause": ev.root_cause, "hypothesis": ev.hypothesis,
                            "base_sha": pr.base_sha, "patch_hash": pr.patch_hash, "branch": pr.branch,
                            "pr_number": pr.pr_number, "pr_url": pr.pr_url, "status": pr.status,
                        })
                        if pr.ok:
                            created_prs.append(pid)
                            if args.deliver:
                                card = build_pr_card(
                                    proposal_id=pid, target=ev.target, fix_layer=ev.fix_layer,
                                    summary=ev.summary, hypothesis=ev.hypothesis, counter_risk=ev.counter_risk,
                                    diff_stat=pr.diff_stat, pr_url=pr.pr_url,
                                )
                                send_personal_card(cfg, card, f"pr-open:{pid}", dry_run=False)
                    store.mark_run_status(run["source"], run["source_id"], "evaluated", evaluated_cursor=max_step)
                if skipped_reasons:
                    summary["skipped_eval"] = skipped_reasons
            summary["created_prs"] = created_prs

        # 5. Weekly governance digest (idempotent per ISO week; optional Feishu Wiki cloud persistence)
        if args.mode == "weekly":
            iso_week, card = build_weekly_digest(cfg, store)
            sent_key = f"weekly_sent:{iso_week}"
            if store.get_kv(sent_key) and not args.force:
                summary["weekly"] = f"already_sent:{iso_week}"
            else:
                if args.deliver:
                    ok, detail = send_personal_card(cfg, card, sent_key, dry_run=args.dry_run)
                    wiki_lines = [card["header"]["title"]["content"]]
                    for el in (card.get("body") or {}).get("elements") or []:
                        if el.get("tag") == "markdown" and el.get("text_size") != "notation":
                            wiki_lines.append(str(el.get("content") or ""))
                    wiki_body = "\n".join(wiki_lines)
                    wiki_ok, wiki_detail = (
                        append_wiki_weekly_log(cfg, iso_week, wiki_body, dry_run=args.dry_run)
                        if cfg.feishu_wiki_doc
                        else (False, "skipped")
                    )
                    summary["weekly"] = {"week": iso_week, "sent": ok, "detail": detail, "wiki": wiki_detail}
                    if ok and not args.dry_run:
                        store.set_kv(sent_key, now_iso())
                else:
                    summary["weekly"] = {"week": iso_week, "preview_title": card["header"]["title"]["content"]}

        print(json.dumps(summary, ensure_ascii=False))
        return 0
    finally:
        lock.close()


def cmd_sync(_args: argparse.Namespace) -> int:
    cfg = load_config()
    ensure_state_dirs(cfg)
    res = sync_from_origin(cfg, StateStore(cfg.db_path))
    print(json.dumps(res.__dict__, ensure_ascii=False))
    return 0 if res.status in {"up_to_date", "synced"} else 1


def cmd_revert(args: argparse.Namespace) -> int:
    cfg = load_config()
    ensure_state_dirs(cfg)
    res = create_revert_pr(cfg, StateStore(cfg.db_path), args.proposal_id, dry_run=args.dry_run)
    print(json.dumps(res.__dict__, ensure_ascii=False))
    return 0 if res.ok else 1


def _now_sgt() -> datetime:
    return datetime.now(SGT)


def _build_event_dedup_key(
    *,
    title: str,
    status: str,
    body: str,
    deliverable: str = "",
    now: Optional[datetime] = None,
) -> str:
    ts_bucket = (now or _now_sgt()).strftime("%Y%m%d%H%M")
    has_deliverable = "1" if deliverable else "0"
    digest_input = f"{has_deliverable}\x00{deliverable}\x00{title}\x00{body}"
    digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:16]
    safe_deliverable = redact_text(deliverable, max_chars=120) if deliverable else "none"
    return f"event:{safe_deliverable}:{status}:{digest}:{ts_bucket}"


def _event_card_bytes(card: Dict[str, object]) -> int:
    return len((json.dumps(card, ensure_ascii=False) + "\n").encode("utf-8"))


def _build_bounded_event_card(
    *,
    title: str,
    color: str,
    tag: str,
    deliverable: str,
    body: str,
) -> Dict[str, object]:
    safe_title = redact_text(title, max_chars=120)
    safe_deliverable = redact_text(deliverable, max_chars=120) if deliverable else ""
    safe_body = redact_text(body, max_chars=2400)
    metrics: List[Tuple[str, str]] = [("状态", tag)]
    if safe_deliverable:
        metrics.append(("交付单元", safe_deliverable))

    def _make(body_slice: str) -> Dict[str, object]:
        return build_status_card(
            title=safe_title,
            color=color,
            tag=tag,
            metrics=metrics,
            body_md=body_slice or " ",
            ref=safe_deliverable,
        )

    card = _make(safe_body)
    if _event_card_bytes(card) <= MAX_CARD_BYTES:
        return card

    lo, hi = 0, len(safe_body)
    best_card = _make("")
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _make(safe_body[:mid])
        if _event_card_bytes(cand) <= MAX_CARD_BYTES:
            best_card = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best_card


def cmd_notify_event(args: argparse.Namespace) -> int:
    title = (args.title or "").strip()
    if not title:
        print("notify-event: --title must be non-blank", file=sys.stderr)
        return 2

    status = args.status
    color, tag = EVENT_STATUS_STYLE[status]
    deliverable = (args.deliverable or "").strip()
    safe_deliverable = redact_text(deliverable, max_chars=120) if deliverable else ""

    card = _build_bounded_event_card(
        title=title,
        color=color,
        tag=tag,
        deliverable=deliverable,
        body=args.body,
    )

    if args.dry_run:
        print(json.dumps(card, ensure_ascii=False))
        return 0

    cfg = load_config()
    dedup_key = _build_event_dedup_key(
        title=title,
        status=status,
        body=args.body,
        deliverable=deliverable,
    )
    ok, detail = send_personal_card(cfg, card, dedup_key, dry_run=False)
    print(json.dumps({
        "ok": ok,
        "detail": detail,
        "status": status,
        "deliverable": safe_deliverable,
    }, ensure_ascii=False))
    return 0 if ok else 1


def cmd_notify_test(args: argparse.Namespace) -> int:
    cfg = load_config()
    card = build_status_card(
        title="dev-flywheel 飞书个人通道连通性验证",
        color="green",
        tag="自检通过",
        metrics=[("通道", "lark-cli --as bot"), ("对象", "本人私聊"), ("隔离", "禁业务群")],
        body_md="已验证 `lark-cli --as bot --user-id` 本人私聊卡片通路正常。\n后续待审批 PR、Watch 红灯与周度大盘将仅投递至本会话。",
        ref="self-test",
    )
    ok, detail = send_personal_card(cfg, card, f"self-test:{args.nonce}", dry_run=not args.deliver)
    print(json.dumps({"ok": ok, "detail": detail, "delivered": args.deliver}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_install_launchd(args: argparse.Namespace) -> int:
    """Install ultra-light weekly-only LaunchAgent by default (1 wakeup/week, near-zero battery impact)."""
    cfg = load_config()
    ensure_state_dirs(cfg)
    la_dir = HOME / "Library/LaunchAgents"
    la_dir.mkdir(parents=True, exist_ok=True)
    bin_path = str(HOME / ".local/bin/dev-flywheel")
    path_env = f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    uid = subprocess.check_output(["id", "-u"], text=True).strip()

    # Always clean up legacy high-frequency daily/sync plists unless explicitly requested
    removed = []
    if not args.with_daily:
        for old_label in ("com.zsy.dev-flywheel.daily", "com.zsy.dev-flywheel.sync"):
            old_plist = la_dir / f"{old_label}.plist"
            if old_plist.exists():
                subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(old_plist)], capture_output=True, check=False)
                old_plist.unlink()
                removed.append(old_label)

    specs = [
        ("com.zsy.dev-flywheel.weekly", [bin_path, "tick", "--mode", "weekly", "--deliver"], "<key>StartCalendarInterval</key>\n  <dict><key>Weekday</key><integer>0</integer><key>Hour</key><integer>10</integer><key>Minute</key><integer>0</integer></dict>"),
    ]
    if args.with_daily:
        specs.append(("com.zsy.dev-flywheel.daily", [bin_path, "tick", "--mode", "daily", "--deliver"], "<key>StartCalendarInterval</key>\n  <dict><key>Hour</key><integer>23</integer><key>Minute</key><integer>30</integer></dict>"))

    written = []
    for label, prog_args, sched_xml in specs:
        plist = la_dir / f"{label}.plist"
        args_xml = "\n    ".join(f"<string>{a}</string>" for a in prog_args)
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    {args_xml}
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>{path_env}</string>
    <key>HOME</key>
    <string>{HOME}</string>
    <key>DEV_WORKFLOW_REPO</key>
    <string>{cfg.repo_root}</string>
  </dict>
  {sched_xml}
  <key>StandardOutPath</key>
  <string>{cfg.state_dir}/logs/{label}.log</string>
  <key>StandardErrorPath</key>
  <string>{cfg.state_dir}/logs/{label}.err.log</string>
</dict>
</plist>
"""
        plist.write_text(xml, encoding="utf-8")
        written.append(str(plist))
        if args.load:
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True, check=False)
            subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], check=True)
    print(json.dumps({"written": written, "removed": removed, "loaded": args.load}, indent=2, ensure_ascii=False))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Compact local SQLite (strip ignored payloads & VACUUM) to keep local disk footprint tiny (<100KB)."""
    cfg = load_config()
    store = StateStore(cfg.db_path)
    with store._conn() as conn:
        conn.execute("UPDATE runs SET signals_json='{}', skills_json='[]', workflow_key='', stage='' WHERE status='ignored'")
        if args.days > 0:
            cutoff = (datetime.now(SGT) - timedelta(days=args.days)).isoformat(timespec="seconds")
            conn.execute("DELETE FROM runs WHERE status='ignored' AND ended_at != '' AND ended_at < ?", (cutoff,))
    import sqlite3
    c = sqlite3.connect(str(cfg.db_path))
    c.execute("VACUUM")
    c.close()
    size_kb = round(cfg.db_path.stat().st_size / 1024, 1) if cfg.db_path.exists() else 0.0
    print(json.dumps({"db_size_kb": size_kb}, ensure_ascii=False))
    return 0


def cmd_dirty(_args: argparse.Namespace) -> int:
    print(json.dumps(check_dirty_repo(load_config().repo_root), indent=2, ensure_ascii=False))
    return 0


def cmd_baseline(_args: argparse.Namespace) -> int:
    """Mark all currently scanned historical runs as evaluated so daily ticks only inspect fresh runs."""
    cfg = load_config()
    ensure_state_dirs(cfg)
    store = StateStore(cfg.db_path)
    marked = 0
    for r in store.list_runs(status="scanned", limit=1000):
        step = json.loads(r["cursor_json"] or "{}").get("max_step", 0)
        store.mark_run_status(r["source"], r["source_id"], "evaluated", evaluated_cursor=step)
        marked += 1
    print(json.dumps({"baselined_runs": marked}, ensure_ascii=False))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    prop = StateStore(load_config().db_path).get_proposal(args.proposal_id)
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


def _match_deliverable_runs(
    all_runs: List[Dict],
    deliverable_id: str,
    req_id: str = "",
    branches: Tuple[str, ...] = (),
) -> List[Dict]:
    """Match combat runs belonging to a deliverable across design, coding, review, and verification."""
    needles = [n.strip() for n in (deliverable_id, req_id, *branches) if n and n.strip() and n.strip() != "-"]
    if not needles:
        return []
    matched: List[Dict] = []
    for r in all_runs:
        if r.get("origin") != "combat":
            continue
        wf = str(r.get("workflow_key") or "")
        sig_raw = str(r.get("signals_json") or "")
        hay = f"{wf}\n{sig_raw}"
        if any(n in hay for n in needles):
            matched.append(r)
    return matched


def should_trigger_post_flow_eval(
    fresh_runs: List[Dict],
    metrics: Optional[Dict[str, object]] = None,
) -> Tuple[bool, List[str]]:
    """0-Token signal & quality-metric gate: return (should_eval, reasons).

    Clean, high-quality flows exit immediately at 0 LLM tokens; evaluation fires
    ONLY when objective transcript friction or delivery quality anomalies exist.
    """
    reasons: List[str] = []
    seen_flags = set()
    total_pb = 0
    for r in fresh_runs:
        sig = json.loads(r.get("signals_json") or "{}")
        for fl in sig.get("flags") or []:
            if fl in HIGH_SIGNAL_FLAGS and fl not in seen_flags:
                seen_flags.add(fl)
                reasons.append(f"flag:{fl}")
        total_pb += len(sig.get("pushbacks") or [])

    m = metrics or {}

    def _fnum(key: str) -> float:
        val = m.get(key)
        if isinstance(val, list):
            val = val[0] if val else 0
        try:
            return float(val or 0)
        except (TypeError, ValueError):
            return 0.0

    hotfix = int(_fnum("hotfix_count"))
    prod_defects = int(_fnum("prod_defects"))
    verdict_raw = m.get("prod_verdict")
    if isinstance(verdict_raw, list):
        verdict_raw = verdict_raw[0] if verdict_raw else ""
    prod_verdict = str(verdict_raw or "").upper()
    fp_rate = _fnum("review_fp_rate")
    rev_fixes = int(_fnum("review_fixes"))
    rev_wf = int(_fnum("review_wont_fix"))
    rev_total = rev_fixes + rev_wf
    if rev_total == 0 and fp_rate > 0 and fp_rate < 1.0 and rev_fixes > 0:
        rev_total = int(round(rev_fixes / max(0.01, 1.0 - fp_rate)))
    self_fails = int(_fnum("self_caught_fails"))
    metric_pb = max(total_pb, int(_fnum("human_pushbacks")))

    if hotfix >= 1:
        reasons.append("metric:hotfix_rework")
    if prod_defects >= 1 or prod_verdict in {"YELLOW", "RED"}:
        reasons.append("metric:prod_escape_or_warn")
    if metric_pb >= 2 and "flag:repeated_user_pushback" not in reasons:
        reasons.append("metric:repeated_pushbacks")
    if fp_rate >= 0.50 and rev_total >= 4:
        reasons.append("metric:high_review_fp_rate")
    if self_fails >= 3:
        reasons.append("metric:excessive_internal_retries")

    return (bool(reasons), reasons)


def _format_metrics_context(deliverable_id: str, stage: str, metrics: Dict[str, object]) -> str:
    if not metrics:
        return ""

    def _scalar(v: object) -> object:
        return v[0] if isinstance(v, list) and v else v

    lines = [
        f"## 本单交付质量度量快照（`{redact_text(deliverable_id, 60)}` · `{stage}`）",
        f"- 提测后打回热修次数（`hotfix_count`）：`{_scalar(metrics.get('hotfix_count', 0))}`",
        f"- 线上观测结论（`prod_verdict` / `prod_defects`）：`{_scalar(metrics.get('prod_verdict', 'PENDING'))}` / `{_scalar(metrics.get('prod_defects', 0))}`",
        f"- 左移终审有效修复（`review_fixes`）：`{_scalar(metrics.get('review_fixes', 0))}` | 审查假阳性率（`review_fp_rate`）：`{_scalar(metrics.get('review_fp_rate', 0.0))}`",
        f"- 内部自检返工轮次（`self_caught_fails`）：`{_scalar(metrics.get('self_caught_fails', 0))}` | 人工纠偏（`human_pushbacks`）：`{_scalar(metrics.get('human_pushbacks', 0))}`",
        f"- 纯执行耗时 / 总千 Token：`{_scalar(metrics.get('exec_minutes', 0.0))}m` / `{_scalar(metrics.get('total_k_tokens', 0.0))} kTok`（`workflow_sha={_scalar(metrics.get('workflow_sha', 'unknown'))}`）",
        "",
    ]
    return "\n".join(lines)


def cmd_post_flow(args: argparse.Namespace) -> int:
    """Event-driven post-deliverable flywheel check triggered on /flow TESTING or CLOSED."""
    cfg = load_config()
    ensure_state_dirs(cfg)
    lock = _acquire_lock(cfg.state_dir / "tick.lock", wait_sec=5.0)
    if lock is None:
        print(json.dumps({"ok": True, "skipped": "lock_held"}))
        return 0

    try:
        store = StateStore(cfg.db_path)
        deliverable_id = args.deliverable_id.strip()
        stage = (args.stage or "TESTING").upper()
        metrics: Dict[str, object] = {}
        if args.metrics_json:
            try:
                metrics = json.loads(args.metrics_json)
            except json.JSONDecodeError:
                metrics = {}

        # 1. 0-Token PR sync + immediate transcript scan + immediate Watch progression
        dry_scanned: List[Dict] = []
        if args.dry_run:
            sync_status = "dry_run_skipped"
            scan_stats = scan_incremental(store, cfg, max_age_days=14, dry_run=True, out_records=dry_scanned)
            dry_runs = _merge_dry_run_runs(store.list_runs(exclude_ignored=False, limit=None), dry_scanned)
            settled = evaluate_watches(cfg, store, dry_run=True, runs_override=dry_runs)
            all_runs = [r for r in dry_runs if r.get("status") != "ignored"]
        else:
            sync_res = sync_from_origin(cfg, store)
            sync_status = sync_res.status
            scan_stats = scan_incremental(store, cfg, max_age_days=14, dry_run=False)
            settled = evaluate_watches(cfg, store, dry_run=False)
            for item in settled:
                if item["status"] == "red" and args.deliver:
                    card = build_status_card(
                        title=f"[Watch 红灯] {item['target']} · {item['proposal_id']}",
                        color="red",
                        tag="回归告警",
                        metrics=[("提案", item["proposal_id"]), ("目标", item["target"]), ("复现次数", str(item["verdict"]["recurrences"]))],
                        body_md=f"合入后真实实战中目标问题再次复现。\n如需一键回滚，运行：`dev-flywheel revert {item['proposal_id']}`",
                        ref=item["proposal_id"],
                    )
                    send_personal_card(cfg, card, f"watch-red:{item['proposal_id']}", dry_run=False)
            all_runs = store.list_runs(exclude_ignored=True, limit=None)

        branches = tuple(b.strip() for b in (args.branch or []) if b and b.strip())
        matched = _match_deliverable_runs(all_runs, deliverable_id, req_id=args.req_id, branches=branches)
        fresh_runs = [r for r in matched if r.get("status") in {"scanned", "retry"}]

        triggered, reasons = should_trigger_post_flow_eval(fresh_runs, metrics)
        out: Dict[str, object] = {
            "ok": True,
            "dry_run": args.dry_run,
            "deliverable": redact_text(deliverable_id, 80),
            "stage": stage,
            "sync": sync_status,
            "matched_runs": len(matched),
            "fresh_runs": len(fresh_runs),
            "watches_settled": settled,
            "triggered": triggered,
            "reasons": reasons,
        }

        if not triggered:
            # Clean flow: 0 LLM tokens spent; mark fresh runs evaluated so daily/weekly won't re-chew them
            if args.dry_run:
                out["planned_action"] = "no_trigger"
            else:
                for r in fresh_runs:
                    step = json.loads(r.get("cursor_json") or "{}").get("max_step", 0)
                    store.mark_run_status(r["source"], r["source_id"], "evaluated", evaluated_cursor=step)
            print(json.dumps(out, ensure_ascii=False))
            return 0

        dedup_hash = hashlib.sha256(f"{deliverable_id}:{stage}:{','.join(sorted(reasons))}".encode()).hexdigest()[:16]
        eval_kv_key = f"post_flow_eval:{dedup_hash}"
        if store.get_kv(eval_kv_key) and not args.force:
            out["skipped_eval"] = "already_evaluated_for_stage_reasons"
            print(json.dumps(out, ensure_ascii=False))
            return 0

        fail_block = store.eval_failure_block_reason("post_flow", dedup_hash)
        if fail_block and not args.force:
            out["skipped_eval"] = fail_block
            fail_rec = store.get_eval_failure("post_flow", dedup_hash) or {}
            out["attempts"] = fail_rec.get("attempts", 0)
            out["cooldown_until"] = fail_rec.get("cooldown_until", "")
            print(json.dumps(out, ensure_ascii=False))
            return 0

        chain_runs = (fresh_runs or matched)[:5]
        skills_union: List[str] = []
        for r in chain_runs:
            for sk in json.loads(r.get("signals_json") or "{}").get("core_skills") or []:
                if sk not in skills_union:
                    skills_union.append(sk)
        fp = hashlib.sha256(f"post_flow:{','.join(sorted(skills_union))}:{','.join(sorted(reasons))}".encode()).hexdigest()[:16]
        if store.active_or_cooling_proposal(fp) and not args.force:
            out["skipped_eval"] = "active_or_cooling_proposal"
            if not args.dry_run:
                for r in fresh_runs:
                    step = json.loads(r.get("cursor_json") or "{}").get("max_step", 0)
                    store.mark_run_status(r["source"], r["source_id"], "evaluated", evaluated_cursor=step)
            print(json.dumps(out, ensure_ascii=False))
            return 0

        # Enforce global daily spend cap unconditionally (even with --force).
        if store.get_daily_eval_count() >= cfg.max_daily_roots:
            out["skipped_eval"] = "daily_eval_budget_exhausted"
            print(json.dumps(out, ensure_ascii=False))
            return 0

        if args.no_eval:
            out["skipped_eval"] = "no_eval_flag"
            print(json.dumps(out, ensure_ascii=False))
            return 0

        if args.dry_run:
            out["planned_action"] = "would_evaluate_and_maybe_propose"
            out["fingerprint"] = fp
            out["dedup_hash"] = dedup_hash
            print(json.dumps(out, ensure_ascii=False))
            return 0

        if sync_status in {"blocked_diverged", "error"}:
            out["skipped_eval"] = f"sync_{sync_status}"
            print(json.dumps(out, ensure_ascii=False))
            return 0

        metrics_md = _format_metrics_context(deliverable_id, stage, metrics)
        chain_md = render_dossier(chain_runs, redact=True, title=f"Post-Flow Chain Dossier ({stage} · {', '.join(reasons)})")
        full_dossier = f"{metrics_md}{chain_md}"

        store.consume_daily_eval_budget("post_flow", dedup_hash)
        evaluator = CodexIsolatedEvaluator(cfg, store)
        ev = _safe_evaluate(evaluator, full_dossier)
        out["eval_ok"] = ev.ok
        out["decision"] = ev.decision
        if not ev.ok:
            fail_rec = store.record_eval_failure(
                "post_flow", dedup_hash, failure_kind=ev.failure_kind, error=ev.raw_error
            )
            out["failure_kind"] = ev.failure_kind
            out["attempts"] = fail_rec["attempts"]
            out["exhausted"] = fail_rec["exhausted"]
            out["cooldown_until"] = fail_rec["cooldown_until"]
            print(json.dumps(out, ensure_ascii=False))
            return 1

        store.clear_eval_failure("post_flow", dedup_hash)
        if ev.decision == "propose":
            pid = store.next_proposal_id()
            pr = create_proposal_pr(cfg, pid, ev, dry_run=False)
            out["proposal_id"] = pid
            out["pr_ok"] = pr.ok
            out["pr_url"] = pr.pr_url
            store.upsert_proposal({
                "id": pid,
                "fingerprint": fp,
                "run_ids": [r["source_id"] for r in chain_runs],
                "target": ev.target,
                "root_cause": ev.root_cause,
                "hypothesis": ev.hypothesis,
                "base_sha": pr.base_sha,
                "patch_hash": pr.patch_hash,
                "branch": pr.branch,
                "pr_number": pr.pr_number,
                "pr_url": pr.pr_url,
                "status": pr.status,
            })
            if pr.ok and args.deliver:
                card = build_pr_card(
                    proposal_id=pid,
                    target=ev.target,
                    fix_layer=ev.fix_layer,
                    summary=ev.summary,
                    hypothesis=ev.hypothesis,
                    counter_risk=ev.counter_risk,
                    diff_stat=pr.diff_stat,
                    pr_url=pr.pr_url,
                )
                send_personal_card(cfg, card, f"pr-open:{pid}", dry_run=False)

        store.set_kv(eval_kv_key, now_iso())
        for r in fresh_runs:
            step = json.loads(r.get("cursor_json") or "{}").get("max_step", 0)
            store.mark_run_status(r["source"], r["source_id"], "evaluated", evaluated_cursor=step)

        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        lock.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dev-flywheel", description="Personal AI dev-workflow evaluation flywheel")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="0-Token incremental scan of local transcripts")
    sp.add_argument("--days", type=int, default=30)
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_scan)

    dp = sub.add_parser("dossier", help="Render compact 3-5KB Markdown execution dossier")
    dp.add_argument("--conv", default="")
    dp.add_argument("--skill", default="")
    dp.add_argument("--workflow", default="")
    dp.add_argument("--last", type=int, default=3)
    dp.add_argument("--days", type=int, default=30)
    dp.add_argument("--refresh", action="store_true")
    dp.add_argument("--raw", action="store_true")
    dp.set_defaults(func=cmd_dossier)

    tp = sub.add_parser("tick", help="Scheduled daily/weekly/sync flywheel cycle")
    tp.add_argument("--mode", choices=("daily", "weekly", "sync"), default="daily")
    tp.add_argument("--days", type=int, default=7)
    tp.add_argument("--dry-run", action="store_true")
    tp.add_argument("--deliver", action="store_true")
    tp.add_argument("--no-eval", action="store_true")
    tp.add_argument("--force", action="store_true")
    tp.set_defaults(func=cmd_tick)

    sub.add_parser("sync", help="Reconcile merged PRs and safely ff-only sync repo").set_defaults(func=cmd_sync)

    rp = sub.add_parser("revert", help="Open a GitHub Revert PR for a merged proposal")
    rp.add_argument("proposal_id")
    rp.add_argument("--dry-run", action="store_true")
    rp.set_defaults(func=cmd_revert)

    np = sub.add_parser("notify-test", help="Verify Feishu bot DM card delivery")
    np.add_argument("--deliver", action="store_true")
    np.add_argument("--nonce", default="v1")
    np.set_defaults(func=cmd_notify_test)

    nep = sub.add_parser("notify-event", help="Send a personal Feishu event notification card")
    nep.add_argument("--title", required=True, help="Card title (non-blank)")
    nep.add_argument("--status", required=True, choices=("info", "ok", "warn", "error"), help="Event status")
    nep.add_argument("--body", required=True, help="Markdown body content")
    nep.add_argument("--deliverable", default="", help="Optional deliverable identifier")
    nep.add_argument("--dry-run", action="store_true", help="Print redacted Card 2.0 JSON without sending")
    nep.set_defaults(func=cmd_notify_event)

    lp = sub.add_parser("install-launchd", help="Install ultra-light weekly-only launchd schedule")
    lp.add_argument("--load", action="store_true")
    lp.add_argument("--with-daily", action="store_true", help="Also enable 23:30 daily tick (off by default to save battery)")
    lp.set_defaults(func=cmd_install_launchd)

    pp = sub.add_parser("prune", help="Compact local SQLite to minimal footprint")
    pp.add_argument("--days", type=int, default=14)
    pp.set_defaults(func=cmd_prune)

    sub.add_parser("dirty", help="Show uncommitted Mode B edits").set_defaults(func=cmd_dirty)
    sub.add_parser("baseline", help="Mark existing scanned runs as evaluated baseline").set_defaults(func=cmd_baseline)

    shp = sub.add_parser("show", help="Show local proposal details & evidence")
    shp.add_argument("proposal_id")
    shp.set_defaults(func=cmd_show)

    sub.add_parser("doctor", help="Verify symlinks, git hooks, privacy gate, and telemetry").set_defaults(func=cmd_doctor)

    pfp = sub.add_parser("post-flow", help="Event-driven 0-Token-gated evaluation after /flow TESTING or CLOSED")
    pfp.add_argument("deliverable_id", help="Deliverable ID reaching TESTING or CLOSED")
    pfp.add_argument("--stage", choices=("TESTING", "CLOSED"), default="TESTING")
    pfp.add_argument("--metrics-json", default="", help="Compact JSON snapshot from flow_metrics.py")
    pfp.add_argument("--req-id", default="", help="Optional requirement ID for cross-window stitching")
    pfp.add_argument("--branch", action="append", default=[], help="Optional git branch names for stitching")
    pfp.add_argument("--deliver", action="store_true", help="Send Feishu DM card when a PR or RED watch fires")
    pfp.add_argument("--dry-run", action="store_true")
    pfp.add_argument("--no-eval", action="store_true", help="Run 0-Token scan & Watch progression only")
    pfp.add_argument("--force", action="store_true")
    pfp.set_defaults(func=cmd_post_flow)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
