"""Watch asynchronous regression verdicts and 0-Token weekly governance digest."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

from flywheel.config import AppConfig, load_manifest
from flywheel.notify import build_status_card
from flywheel.scan import check_dirty_repo, query_orch_telemetry
from flywheel.state import StateStore, now_iso
import install as installer

SGT = timezone(timedelta(hours=8))

ROOT_CAUSE_FLAG_MAP = {
    "missing_build_branch_guard": "shared_branch_ci_violation",
    "shared_branch_ci_violation": "shared_branch_ci_violation",
    "review_baseline_pollution": "review_baseline_pollution",
    "sandbox_write_conflict": "sandbox_write_conflict",
    "output_bloat": "output_bloat_or_heavy_review",
    "ask_question_leak": "ask_question_leak",
}


def evaluate_watches(cfg: AppConfig, store: StateStore) -> List[Dict[str, Any]]:
    """Collect post-deployment combat runs for active watches and emit green/yellow/red/inconclusive verdicts."""
    settled: List[Dict[str, Any]] = []
    now = now_iso()
    combat_runs = store.list_runs(limit=300)

    for w in store.list_watches(status="watching"):
        criteria = json.loads(w["criteria_json"] or "{}")
        obs: List[Dict[str, Any]] = json.loads(w["observations_json"] or "[]")
        seen_keys = {o["key"] for o in obs}
        created_at = w["created_at"]
        target = w["target"]
        target_flag = ROOT_CAUSE_FLAG_MAP.get(str(criteria.get("root_cause") or ""), "")

        for r in combat_runs:
            if (r.get("ended_at") or "") <= created_at:
                continue
            sig = json.loads(r["signals_json"] or "{}")
            if target and target not in (sig.get("core_skills") or []) and target != "AGENTS.md":
                continue
            sample_key = r.get("workflow_key") or r["source_id"]
            if sample_key in seen_keys:
                continue
            seen_keys.add(sample_key)
            flags = set(sig.get("flags") or [])
            obs.append({
                "key": sample_key,
                "ended_at": r.get("ended_at", ""),
                "target_recurred": bool(target_flag and target_flag in flags),
                "bloat_or_pushback": bool(flags & {"output_bloat_or_heavy_review", "high_context_pressure", "repeated_user_pushback"}),
            })

        recurrences = sum(1 for o in obs if o["target_recurred"])
        side_effects = sum(1 for o in obs if o["bloat_or_pushback"])
        new_status = "watching"
        verdict: Dict[str, Any] = {"samples": len(obs), "recurrences": recurrences, "side_effects": side_effects}

        if recurrences >= 1:
            new_status = "red"
            verdict["reason"] = "target_issue_recurred_after_deploy"
        elif len(obs) >= int(w["required_samples"]):
            new_status = "yellow" if side_effects > len(obs) // 2 else "green"
            verdict["reason"] = "guardrail_side_effects" if new_status == "yellow" else "verified_clean"
        elif now > w["deadline"]:
            new_status = "inconclusive"
            verdict["reason"] = "deadline_reached_insufficient_samples"

        if new_status != "watching" or len(obs) != len(json.loads(w["observations_json"] or "[]")):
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


def build_weekly_digest(cfg: AppConfig, store: StateStore) -> Tuple[str, Dict[str, Any]]:
    """0-Token weekly governance digest aggregated strictly from SQLite + local repo checks."""
    now = datetime.now(SGT)
    iso_week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    cutoff = (now - timedelta(days=7)).isoformat(timespec="seconds")

    runs_7d = [r for r in store.list_runs(limit=500) if (r.get("ended_at") or "") >= cutoff]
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
