"""Watch asynchronous regression verdicts and 0-Token weekly governance digest."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flywheel.config import STATE_DIR, AppConfig, load_manifest
from flywheel.notify import build_status_card
from flywheel.scan import check_dirty_repo, query_orch_telemetry
from flywheel.state import StateStore, now_iso, parse_iso_utc
import install as installer

SGT = timezone(timedelta(hours=8))

ROOT_CAUSE_FLAG_MAP = {
    "missing_build_branch_guard": "shared_branch_ci_violation",
    "missing_shared_branch_guard": "shared_branch_ci_violation",
    "shared_branch_ci_violation": "shared_branch_ci_violation",
    "review_baseline_pollution": "review_baseline_pollution",
    "sandbox_write_conflict": "sandbox_write_conflict",
    "output_bloat": "output_bloat_or_heavy_review",
    "output_bloat_or_heavy_review": "output_bloat_or_heavy_review",
    "ask_question_leak": "ask_question_leak",
    "repeated_user_pushback": "repeated_user_pushback",
    "high_context_pressure": "high_context_pressure",
    "inflight_mode_b_edit": "inflight_mode_b_edit",
}


def _is_after(ts_a: str, ts_b: str) -> bool:
    """Compare two ISO timestamps in UTC; return True iff ts_a > ts_b."""
    dt_a = parse_iso_utc(ts_a)
    dt_b = parse_iso_utc(ts_b)
    if dt_a is not None and dt_b is not None:
        return dt_a > dt_b
    return bool(ts_a and ts_b and ts_a > ts_b)


def evaluate_watches(
    cfg: AppConfig,
    store: StateStore,
    *,
    dry_run: bool = False,
    runs_override: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Collect post-deployment combat runs for active watches and emit green/yellow/red/inconclusive verdicts."""
    active_watches = store.list_watches(status="watching")
    if not active_watches:
        return []

    settled: List[Dict[str, Any]] = []
    now = now_iso()
    if runs_override is not None:
        combat_runs = [
            r for r in runs_override
            if r.get("origin", "combat") == "combat" and r.get("status") != "ignored"
        ]
    else:
        combat_runs = store.list_runs(exclude_ignored=True, limit=None)

    for w in active_watches:
        criteria = json.loads(w["criteria_json"] or "{}")
        orig_obs: List[Dict[str, Any]] = json.loads(w["observations_json"] or "[]")
        obs_by_key: Dict[str, Dict[str, Any]] = {}
        for item in orig_obs:
            copied = dict(item)
            copied["run_ids"] = list(copied.get("run_ids") or [])
            obs_by_key[copied["key"]] = copied

        created_at = w["created_at"]
        target = w["target"]
        raw_root_cause = str(criteria.get("root_cause") or "").strip()
        target_flag = ROOT_CAUSE_FLAG_MAP.get(raw_root_cause, "")

        # Aggregate ALL post-deployment matching runs per workflow so a newer clean run
        # never masks an earlier regression in the same workflow.
        for r in combat_runs:
            ended_at = str(r.get("ended_at") or "")
            if not ended_at or not _is_after(ended_at, created_at):
                continue
            sig = json.loads(r["signals_json"] or "{}")
            if target and target not in (sig.get("core_skills") or []) and target != "AGENTS.md":
                continue
            sample_key = r.get("workflow_key") or r["source_id"]
            flags = set(sig.get("flags") or [])
            run_recurred = bool(target_flag and target_flag in flags)
            run_side_effect = bool(flags & {"output_bloat_or_heavy_review", "high_context_pressure", "repeated_user_pushback"})
            run_id = str(r["source_id"])

            existing = obs_by_key.get(sample_key)
            if existing is None:
                obs_by_key[sample_key] = {
                    "key": sample_key,
                    "ended_at": ended_at,
                    "run_ids": [run_id],
                    "target_recurred": run_recurred,
                    "bloat_or_pushback": run_side_effect,
                }
            else:
                if run_id not in existing["run_ids"]:
                    existing["run_ids"].append(run_id)
                existing["target_recurred"] = bool(existing.get("target_recurred") or run_recurred)
                existing["bloat_or_pushback"] = bool(existing.get("bloat_or_pushback") or run_side_effect)
                if _is_after(ended_at, str(existing.get("ended_at") or "")):
                    existing["ended_at"] = ended_at

        obs = list(obs_by_key.values())
        recurrences = sum(1 for o in obs if o["target_recurred"])
        side_effects = sum(1 for o in obs if o["bloat_or_pushback"])
        new_status = "watching"
        verdict: Dict[str, Any] = {"samples": len(obs), "recurrences": recurrences, "side_effects": side_effects}

        if recurrences >= 1:
            new_status = "red"
            verdict["reason"] = "target_issue_recurred_after_deploy"
        elif not target_flag:
            # Unmapped root_cause can NEVER be verified green.
            verdict["unmapped_root_cause"] = raw_root_cause
            if len(obs) >= int(w["required_samples"]):
                if side_effects > len(obs) // 2:
                    new_status = "yellow"
                    verdict["reason"] = "guardrail_side_effects"
                else:
                    new_status = "inconclusive"
                    verdict["reason"] = "unmapped_root_cause_cannot_verify_clean"
            elif _is_after(now, str(w["deadline"] or "")):
                new_status = "inconclusive"
                verdict["reason"] = "unmapped_root_cause_deadline_reached"
        elif len(obs) >= int(w["required_samples"]):
            new_status = "yellow" if side_effects > len(obs) // 2 else "green"
            verdict["reason"] = "guardrail_side_effects" if new_status == "yellow" else "verified_clean"
        elif _is_after(now, str(w["deadline"] or "")):
            new_status = "inconclusive"
            verdict["reason"] = "deadline_reached_insufficient_samples"

        obs_changed = json.dumps(obs, sort_keys=True, ensure_ascii=False) != json.dumps(
            orig_obs, sort_keys=True, ensure_ascii=False
        )
        if new_status != "watching" or obs_changed:
            if not dry_run:
                w["observations"] = obs
                w["status"] = new_status
                w["verdict"] = verdict
                w["baseline"] = json.loads(w["baseline_json"] or "{}")
                w["criteria"] = criteria
                store.upsert_watch(w)
            if new_status != "watching":
                settled.append({"proposal_id": w["proposal_id"], "target": target, "status": new_status, "verdict": verdict})
    return settled


def _skill_budget_overages(repo_root: Path) -> List[str]:
    manifest = load_manifest(repo_root)
    over = []
    for name, cfg in manifest.get("skills", {}).items():
        if not cfg.get("evaluate"):
            continue
        md = repo_root / cfg["source"] / "SKILL.md"
        if md.is_file():
            b = md.stat().st_size
            lines = len(md.read_text(encoding="utf-8", errors="replace").splitlines())
            if b > 12_288 or lines > 120:
                over.append(f"`{name}` ({b / 1024:.1f}KB/{lines}L)")
    return over


def _query_delivery_metrics_summary(cfg: AppConfig) -> Dict[str, Any]:
    """Best-effort 0-Token lookup of Feishu `交付度量` summary for production weekly digests."""
    if cfg.state_dir != STATE_DIR:
        return {}
    script = cfg.repo_root / "skills/workflow/flow/scripts/flow_metrics.py"
    if not script.is_file():
        return {}
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "summary", "--json"],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        data = json.loads(proc.stdout)
        return data.get("summary") or {} if data.get("ok") else {}
    except Exception:
        return {}


def build_weekly_digest(cfg: AppConfig, store: StateStore) -> Tuple[str, Dict[str, Any]]:
    """0-Token weekly governance digest aggregated strictly from SQLite + local repo checks."""
    now = datetime.now(SGT)
    iso_week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    cutoff = (now - timedelta(days=7)).isoformat(timespec="seconds")

    runs_7d = [r for r in store.list_runs(limit=500) if _is_after(str(r.get("ended_at") or ""), cutoff) or str(r.get("ended_at") or "") == cutoff]
    pushbacks_7d = sum(len(json.loads(r["signals_json"] or "{}").get("pushbacks") or []) for r in runs_7d)
    flag_counts: Dict[str, int] = {}
    for r in runs_7d:
        for fl in json.loads(r["signals_json"] or "{}").get("flags") or []:
            flag_counts[fl] = flag_counts.get(fl, 0) + 1

    props = store.list_proposals(limit=100)
    open_prs = [p for p in props if p["status"] == "pr_open"]
    watches = store.list_watches()
    w_counts = {s: sum(1 for w in watches if w["status"] == s) for s in ("watching", "green", "yellow", "red")}

    dirty = check_dirty_repo(cfg.repo_root)
    _, rule_lines = installer.run_install(apply=False, repo_root=cfg.repo_root)
    rules_drift = [l for l in rule_lines if l.startswith("[rules]") and not l.endswith(": ok")]
    over_budget = _skill_budget_overages(cfg.repo_root)
    telem = query_orch_telemetry(days=7)

    top_flags = sorted(flag_counts.items(), key=lambda x: -x[1])[:3]
    lines = ["**本周高信号摩擦 Top 3**"]
    if top_flags:
        for fl, cnt in top_flags:
            lines.append(f"- `{fl}`：{cnt} 次")
    else:
        lines.append("- 本周无新增高频摩擦信号")

    lines.append("\n**治理与卫生检查**")
    lines.append(f"- Mode B 未提交手改：{len(dirty['files'])} 项" + (f"（`{', '.join(f[:40] for f in dirty['files'][:3])}`）" if dirty["files"] else "（干净）"))
    lines.append(f"- 多端 AGENTS.md 漂移：{len(rules_drift)} 项" + (f"（{'; '.join(rules_drift)}）" if rules_drift else "（同步一致）"))
    lines.append(f"- 超 12KB/120L 预算技能：{', '.join(over_budget) if over_budget else '无'}")
    lines.append(f"- Watch 状态：绿 {w_counts['green']} / 黄 {w_counts['yellow']} / 红 {w_counts['red']} / 观察中 {w_counts['watching']}")
    if telem.get("agy"):
        agy_t = telem["agy"]
        lines.append(f"- 7d `agy` 委派：{agy_t['n']} 次（>30m：{agy_t['gt30m']} 次，最长 {int(agy_t['max_dur'] or 0)//60}m）")

    dm = _query_delivery_metrics_summary(cfg)
    if dm.get("count"):
        lines.append(f"\n**交付质量度量（累计 {dm['count']} 单 / 已结项 {dm.get('closed_count', 0)} 单）**")
        lines.append(
            f"- 一次提测通过率：{dm.get('first_pass_rate', 0) * 100:.1f}%（均热修 {dm.get('avg_hotfix', 0)} 次）"
            f" | 线上绿灯：{dm.get('prod_green_closed', 0)}/{dm.get('closed_count', 0)}（逃逸缺陷 {dm.get('prod_defects_total', 0)}）"
        )
        lines.append(
            f"- 左移终审均修：{dm.get('avg_review_fixes', 0)} 项（假阳性 {dm.get('avg_review_fp_rate', 0) * 100:.1f}%）"
            f" | 均纠偏：{dm.get('avg_human_pushbacks', 0)} 次 | 均耗：{dm.get('avg_exec_minutes', 0)}m / {dm.get('avg_total_k_tokens', 0)} kTok"
        )
        by_sha = list((dm.get("by_workflow_sha") or {}).items())[-2:]
        if len(by_sha) >= 2:
            ab = " vs ".join(
                f"`{sha}`({v['count']}单:一过{v['first_pass_rate']*100:.0f}%/假阳{v['avg_review_fp_rate']*100:.0f}%)"
                for sha, v in by_sha
            )
            lines.append(f"- 框架版本对比：{ab}")

    if open_prs:
        lines.append("\n**待审批 PR**")
        for p in open_prs[:3]:
            lines.append(f"- `{p['id']}` ({p['target']}): {p['pr_url'] or p['branch']}")

    card = build_status_card(
        title=f"开发工具流周报 · {iso_week}",
        color="red" if w_counts["red"] > 0 else ("orange" if open_prs or dirty["dirty"] else "green"),
        tag="周度大盘",
        metrics=[
            ("7d 实战流", str(len(runs_7d))),
            ("人工纠偏", str(pushbacks_7d)),
            ("待审 PR", str(len(open_prs))),
        ],
        body_md="\n".join(lines),
        action_label="查看待审批 PR" if open_prs and open_prs[0].get("pr_url") else "",
        action_url=open_prs[0]["pr_url"] if open_prs and open_prs[0].get("pr_url") else "",
        ref=iso_week,
    )
    return iso_week, card
