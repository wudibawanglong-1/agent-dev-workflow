"""0-Token incremental transcript scanner, cross-window workflow stitcher, and compact dossier builder."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from flywheel.config import (
    AGY_CLI_BRAIN,
    AGY_UI_BRAIN,
    CODEX_SESSIONS,
    ORCH_METRICS_DB,
    STAGE_BY_SKILL,
    AppConfig,
    core_eval_skills,
    load_manifest,
    resolve_orch_metrics_db,
)
from flywheel.privacy import redact_text
from flywheel.state import StateStore

SGT = timezone(timedelta(hours=8))

SKILL_PATH_RE = re.compile(r"/skills/(?:(?:workflow|agents|engineering|utilities|core|extra)/)?([a-z0-9_-]+)/SKILL\.md")
SLASH_SKILL_RE = re.compile(r"(?:^|\s)/([a-z][a-z0-9_-]{2,30})\b")
DEMAND_ID_RE = re.compile(r"(?:需求\s*ID\s*[:：]|feature/[a-zA-Z0-9._-]+-)(\d{8,12})\b")
FEATURE_BRANCH_RE = re.compile(r"\b((?:feature|hotfix)/[a-zA-Z0-9._-]{4,80})\b")
FEISHU_DOC_RE = re.compile(r"feishu\.cn/(?:wiki|docx)/([A-Za-z0-9]{16,36})")

PUSHBACK_RE = re.compile(
    r"(为什么|干嘛|怎么构建|偏重|太差|太重|漏了|错了|有问题|驳回|失权|不要.*兼容|尽量不要|不用硬写|不构建test|不派agy|没验出来|怎么就)"
)
SHARED_BRANCH_BUILD_RE = re.compile(r"(不构建test|构建自己的分支|构建这个分支)")
REVIEW_BASELINE_RE = re.compile(r"(为什么会扫描到|没改到这个东西|为什么这么多p0|origin/master.*1[0-9]{3})")
SANDBOX_CONFLICT_RE = re.compile(r"(--sandbox\s+read-only|Read-only file system|readonly.*写入|只读沙箱)")
BLOAT_RE = re.compile(r"(251\s*KB|1,?476\s*行|方案偏重|做一下减法|产出.*膨胀|round.?cap|R3-[12])", re.I)


@dataclass(frozen=True)
class ScanStats:
    checked_files: int
    parsed_files: int
    combat_runs: int
    high_signal_runs: int


def _iso_from_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=SGT).isoformat(timespec="seconds")


def _extract_user_text(content: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
    text = m.group(1) if m else content
    return text.strip()


def _skill_content_hash(skill_name: str, repo_root: Path) -> Tuple[str, int, int]:
    manifest = load_manifest(repo_root)
    cfg = manifest.get("skills", {}).get(skill_name)
    if not cfg:
        return ("", 0, 0)
    md = repo_root / cfg["source"] / "SKILL.md"
    if not md.is_file():
        return ("", 0, 0)
    raw = md.read_bytes()
    return (hashlib.sha256(raw).hexdigest()[:12], len(raw), len(raw.splitlines()))


def _detect_stage(skills: Sequence[str]) -> str:
    # Prefer the most downstream workflow stage present in the session
    order = {
        "Delivery": 1,
        "Design": 2,
        "Implementation": 3,
        "Verification": 4,
        "Review": 5,
        "Release": 6,
    }
    best = ""
    for s in skills:
        st = STAGE_BY_SKILL.get(s, "")
        if st and order.get(st, 0) > order.get(best, 0):
            best = st
    return best or "General"


def _compute_workflow_key(demand_ids: Set[str], branches: Set[str], doc_tokens: Set[str]) -> str:
    """Strong-evidence-only workflow key; prefer missing over false merge."""
    if len(demand_ids) == 1:
        return f"demand:{next(iter(demand_ids))}"
    clean_branches = {b for b in branches if b not in {"master", "main", "test", "origin/test"}}
    if len(clean_branches) == 1:
        return f"branch:{next(iter(clean_branches))}"
    if len(doc_tokens) == 1:
        return f"doc:{next(iter(doc_tokens))}"
    if demand_ids:
        return f"demand:{sorted(demand_ids)[0]}"
    return ""


def parse_agy_transcript(
    path: Path,
    source: str,
    source_id: str,
    core_skills: Set[str],
    cfg: AppConfig,
) -> Dict[str, Any]:
    """Deterministically extract efficiency, skill attribution, workflow keys, and friction signals."""
    st = path.stat()
    skills_loaded: Set[str] = set()
    demand_ids: Set[str] = set()
    branches: Set[str] = set()
    doc_tokens: Set[str] = set()
    pushbacks: List[Dict[str, Any]] = []
    tool_errors: List[str] = []
    inflight_edits: List[str] = []
    flags: Set[str] = set()
    ask_question_count = 0
    read_skill_counts: Dict[str, int] = {}
    user_turns = 0
    peak_tokens = 0
    prev_tokens = 0
    compactions = 0
    last_ts = ""
    first_prompt = ""
    is_flywheel_eval = False
    max_step = 0
    has_any_step = False
    saw_read_only = False
    saw_write_fail = False
    review_rounds = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                step = json.loads(raw_line)
            except json.JSONDecodeError:
                continue  # Safe against trailing partial JSONL write

            raw_step_idx = step.get("step_index")
            if raw_step_idx is not None:
                parsed_idx = int(raw_step_idx)
                max_step = max(max_step + 1, parsed_idx) if has_any_step else parsed_idx
                step_idx = parsed_idx
            else:
                max_step = (max_step + 1) if has_any_step else 1
                step_idx = max_step
            has_any_step = True
            ts = str(step.get("created_at") or "")
            if ts:
                last_ts = ts

            stype = str(step.get("type") or "")
            content = str(step.get("content") or "")

            # Physical anti-self-loop check inside content/paths
            if str(cfg.state_dir / "runtime") in content or "[FLYWHEEL-EVAL]" in content:
                is_flywheel_eval = True

            if stype == "USER_INPUT":
                user_turns += 1
                utext = _extract_user_text(content)
                if not first_prompt:
                    first_prompt = utext[:160]
                for m in SLASH_SKILL_RE.finditer(utext):
                    cand = m.group(1)
                    if cand in core_skills or cand in STAGE_BY_SKILL:
                        skills_loaded.add(cand)
                for m in DEMAND_ID_RE.finditer(utext):
                    demand_ids.add(m.group(1))
                for m in FEATURE_BRANCH_RE.finditer(utext):
                    branches.add(m.group(1))
                for m in FEISHU_DOC_RE.finditer(utext):
                    doc_tokens.add(m.group(1))
                if (
                    user_turns > 1
                    and len(utext) <= 240
                    and "\n  " not in utext
                    and PUSHBACK_RE.search(utext)
                    and len(pushbacks) < 12
                ):
                    pushbacks.append({"step": step_idx, "text": utext[:180]})
                if SHARED_BRANCH_BUILD_RE.search(utext):
                    flags.add("shared_branch_ci_violation")
                if REVIEW_BASELINE_RE.search(utext):
                    flags.add("review_baseline_pollution")
                if BLOAT_RE.search(utext):
                    flags.add("output_bloat_or_heavy_review")

            elif stype == "PLANNER_RESPONSE":
                inp = int(step.get("input_tokens") or 0) + int(step.get("cache_read_tokens") or 0)
                if inp > peak_tokens:
                    peak_tokens = inp
                if prev_tokens >= 150_000 and 0 < inp < prev_tokens * 0.5:
                    compactions += 1
                if inp > 0:
                    prev_tokens = inp

                for tc in step.get("tool_calls") or []:
                    name = str(tc.get("name") or "")
                    args_str = json.dumps(tc.get("args") or {}, ensure_ascii=False)
                    if str(cfg.state_dir / "runtime") in args_str:
                        is_flywheel_eval = True
                    if name == "ask_question":
                        ask_question_count += 1
                    elif name == "read_file":
                        m = SKILL_PATH_RE.search(args_str)
                        if m:
                            sk = m.group(1)
                            skills_loaded.add(sk)
                            read_skill_counts[sk] = read_skill_counts.get(sk, 0) + 1
                    elif name in {"edit_file", "write_file"}:
                        m = SKILL_PATH_RE.search(args_str)
                        if m:
                            inflight_edits.append(m.group(1))
                    elif name == "run_command":
                        if "--sandbox read-only" in args_str or "--sandbox 'read-only'" in args_str:
                            saw_read_only = True
                        if SHARED_BRANCH_BUILD_RE.search(args_str):
                            flags.add("shared_branch_ci_violation")
                        for m in DEMAND_ID_RE.finditer(args_str):
                            demand_ids.add(m.group(1))
                        for m in FEATURE_BRANCH_RE.finditer(args_str):
                            branches.add(m.group(1))

            else:
                if step.get("status") == "ERROR" or "Command exited with code " in content:
                    m_code = re.search(r"Command exited with code (\d+)", content)
                    if (m_code and m_code.group(1) != "0") or step.get("status") == "ERROR":
                        meaningful = [
                            ln.strip() for ln in content.splitlines()
                            if ln.strip() and not ln.strip().startswith(("No output from", "</SYSTEM_MESSAGE>", "Created At:", "Completed At:"))
                        ]
                        sig = meaningful[-1][:100] if meaningful else ""
                        if sig and len(tool_errors) < 12 and sig not in tool_errors:
                            tool_errors.append(sig)
                if SANDBOX_CONFLICT_RE.search(content):
                    saw_write_fail = True
                if REVIEW_BASELINE_RE.search(content):
                    flags.add("review_baseline_pollution")
                if BLOAT_RE.search(content):
                    flags.add("output_bloat_or_heavy_review")
                if re.search(r"\bR[4-9]\b|第\s*[5-9]\s*轮审查", content):
                    review_rounds = max(review_rounds, 5)

    if saw_read_only and saw_write_fail:
        flags.add("sandbox_write_conflict")
    if ask_question_count >= 2:
        flags.add("ask_question_leak")
    if review_rounds >= 5:
        flags.add("output_bloat_or_heavy_review")
    if peak_tokens >= 350_000 or compactions >= 1:
        flags.add("high_context_pressure")
    if len(pushbacks) >= 2:
        flags.add("repeated_user_pushback")
    if inflight_edits:
        flags.add("inflight_mode_b_edit")

    core_hit = sorted(s for s in skills_loaded if s in core_skills)
    if is_flywheel_eval:
        origin = "evaluation"
        status = "ignored"
    elif not core_hit:
        origin = "combat"
        status = "ignored"
    else:
        origin = "combat"
        status = "scanned"

    skill_versions = []
    for sk in sorted(skills_loaded):
        h, nbytes, nlines = _skill_content_hash(sk, cfg.repo_root)
        skill_versions.append({
            "skill": sk,
            "content_hash": h,
            "bytes": nbytes,
            "lines": nlines,
            "confidence": "inferred" if h else "unknown",
        })

    compact_signals = (
        {}
        if status == "ignored"
        else {
            "core_skills": core_hit,
            "first_prompt": first_prompt,
            "user_turns": user_turns,
            "peak_tokens": peak_tokens,
            "compactions": compactions,
            "ask_question_count": ask_question_count,
            "tool_error_count": len(tool_errors),
            "tool_errors": tool_errors[:6],
            "pushbacks": pushbacks[:8],
            "inflight_edits": sorted(set(inflight_edits)),
            "read_thrash": {k: v for k, v in read_skill_counts.items() if v >= 4},
            "flags": sorted(flags),
            "demand_ids": sorted(demand_ids)[:3],
            "branches": sorted(branches)[:3],
            "doc_tokens": sorted(doc_tokens)[:3],
        }
    )

    return {
        "source": source,
        "source_id": source_id,
        "root_id": "",
        "origin": origin,
        "workflow_key": "" if status == "ignored" else _compute_workflow_key(demand_ids, branches, doc_tokens),
        "stage": "" if status == "ignored" else _detect_stage(core_hit or list(skills_loaded)),
        "skills": [] if status == "ignored" else skill_versions,
        "cursor": {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "max_step": max_step},
        "ended_at": last_ts or _iso_from_mtime(st.st_mtime),
        "evaluated_cursor": 0,
        "status": status,
        "signals": compact_signals,
    }


def _iter_transcript_sources(
    agy_ui_root: Path = AGY_UI_BRAIN,
    agy_cli_root: Path = AGY_CLI_BRAIN,
    max_age_days: int = 30,
) -> Iterable[Tuple[str, str, Path]]:
    cutoff = datetime.now(timezone.utc).timestamp() - max_age_days * 86400
    for source, root in (("agy-ui", agy_ui_root), ("agy-cli", agy_cli_root)):
        if not root.is_dir():
            continue
        for d in root.iterdir():
            if not d.is_dir() or d.name == "tempmediaStorage":
                continue
            tx = d / ".system_generated/logs/transcript.jsonl"
            if tx.is_file():
                try:
                    if tx.stat().st_mtime >= cutoff:
                        yield (source, d.name, tx)
                except OSError:
                    continue


def record_to_db_row(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Convert an in-memory parse_agy_transcript record to the row dict shape returned by StateStore."""
    return {
        "source": rec["source"],
        "source_id": rec["source_id"],
        "root_id": rec.get("root_id", ""),
        "origin": rec.get("origin", "combat"),
        "workflow_key": rec.get("workflow_key", ""),
        "stage": rec.get("stage", ""),
        "skills_json": json.dumps(rec.get("skills", []), ensure_ascii=False),
        "cursor_json": json.dumps(rec.get("cursor", {}), ensure_ascii=False),
        "ended_at": rec.get("ended_at", ""),
        "signals_json": json.dumps(rec.get("signals", {}), ensure_ascii=False),
        "evaluated_cursor": int(rec.get("evaluated_cursor", 0)),
        "status": rec.get("status", "scanned"),
        "retry_at": rec.get("retry_at", ""),
    }


def scan_incremental(
    store: StateStore,
    cfg: AppConfig,
    *,
    agy_ui_root: Path = AGY_UI_BRAIN,
    agy_cli_root: Path = AGY_CLI_BRAIN,
    max_age_days: int = 30,
    dry_run: bool = False,
    out_records: Optional[List[Dict[str, Any]]] = None,
) -> ScanStats:
    """Stat-first incremental scan: <1s and 0 tokens when no files changed."""
    skills = core_eval_skills(cfg.repo_root)
    cursors = {
        "agy-ui": store.get_run_cursor_map("agy-ui"),
        "agy-cli": store.get_run_cursor_map("agy-cli"),
    }
    checked = parsed = combat = high_sig = 0
    high_signal_flags = {
        "shared_branch_ci_violation",
        "review_baseline_pollution",
        "sandbox_write_conflict",
        "output_bloat_or_heavy_review",
        "repeated_user_pushback",
    }

    for source, source_id, tx_path in _iter_transcript_sources(agy_ui_root, agy_cli_root, max_age_days):
        checked += 1
        prev = cursors[source].get(source_id)
        if prev and prev["origin"] == "evaluation":
            continue
        try:
            st = tx_path.stat()
        except OSError:
            continue
        if prev and prev["cursor"].get("mtime_ns") == st.st_mtime_ns and prev["cursor"].get("size") == st.st_size:
            continue

        rec = parse_agy_transcript(tx_path, source, source_id, skills, cfg)
        parsed += 1
        if rec["origin"] == "combat" and rec["status"] == "scanned":
            combat += 1
            if set(rec["signals"]["flags"]) & high_signal_flags:
                high_sig += 1
        if out_records is not None:
            out_records.append(record_to_db_row(rec))
        if not dry_run:
            store.upsert_run(rec)

    return ScanStats(checked_files=checked, parsed_files=parsed, combat_runs=combat, high_signal_runs=high_sig)


def query_orch_telemetry(days: int = 7, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Read optional orch-metrics SQLite summary without mutating it."""
    target = resolve_orch_metrics_db() if db_path is None else Path(db_path)
    if not target.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT runner, COUNT(*) AS n, SUM(CASE WHEN exit_code=0 THEN 1 ELSE 0 END) AS ok, "
            "AVG(duration_seconds) AS avg_dur, MAX(duration_seconds) AS max_dur, "
            "SUM(CASE WHEN duration_seconds > 1800 THEN 1 ELSE 0 END) AS gt30m "
            "FROM runs WHERE "
            "(typeof(ts) = 'integer' AND ts >= CAST(strftime('%s', 'now', ?) AS INTEGER)) "
            "OR (typeof(ts) != 'integer' AND ts >= datetime('now', ?)) "
            "GROUP BY runner",
            (f"-{days} days", f"-{days} days"),
        ).fetchall()
        conn.close()
        return {r["runner"]: dict(r) for r in rows}
    except Exception:
        return {}


def render_dossier(runs: Sequence[Dict[str, Any]], *, redact: bool = True, title: str = "Workflow Dossier") -> str:
    """Render a compact 3-5KB Markdown dossier for fresh-window evaluation or local inspection."""
    lines = [f"# {title}", ""]
    if not runs:
        lines.append("_No matching combat runs found._")
        return "\n".join(lines) + "\n"

    for r in runs:
        sig = json.loads(r["signals_json"] or "{}") if isinstance(r.get("signals_json"), str) else r.get("signals", {})
        skills = json.loads(r["skills_json"] or "[]") if isinstance(r.get("skills_json"), str) else r.get("skills", [])
        cid = r["source_id"][:8] if redact else r["source_id"]
        wf = r.get("workflow_key") or "unlinked"
        lines.append(f"## [{r.get('stage', 'General')}] {r['source']}:{cid} ({r.get('ended_at', '')[:16]})")
        lines.append(f"- Workflow: `{wf}` | Status: `{r.get('status')}` | Core skills: `{', '.join(sig.get('core_skills', []))}`")
        lines.append(
            f"- Efficiency: turns={sig.get('user_turns', 0)}, peak_tokens={sig.get('peak_tokens', 0):,}, "
            f"compactions={sig.get('compactions', 0)}, errors={sig.get('tool_error_count', 0)}, ask_q={sig.get('ask_question_count', 0)}"
        )
        if sig.get("flags"):
            lines.append(f"- Flags: `{', '.join(sig['flags'])}`")
        over_budget = [s for s in skills if s.get("bytes", 0) > 12_288 or s.get("lines", 0) > 120]
        if over_budget:
            ob_str = ", ".join(f"{s['skill']}({s['bytes']//1024}KB/{s['lines']}L)" for s in over_budget)
            lines.append(f"- Over 12KB/120L budget: {ob_str}")
        if sig.get("pushbacks"):
            lines.append("- User pushbacks:")
            for pb in sig["pushbacks"][:4]:
                txt = redact_text(pb["text"], 140) if redact else pb["text"][:140]
                lines.append(f"  - [step {pb['step']}] {txt}")
        if sig.get("tool_errors"):
            lines.append("- Deduplicated errors:")
            for err in sig["tool_errors"][:3]:
                lines.append(f"  - `{redact_text(err, 120) if redact else err[:120]}`")
        if sig.get("inflight_edits"):
            lines.append(f"- Mode B inline skill edits: `{', '.join(sig['inflight_edits'])}`")
        lines.append("")

    body = "\n".join(lines)
    return redact_text(body, max_chars=5000) if redact else body[:8000]


def check_dirty_repo(repo_root: Path) -> Dict[str, Any]:
    """Detect uncommitted Mode B edits inside ~/agent-dev-workflow."""
    st = subprocess.run(["git", "-C", str(repo_root), "status", "--porcelain"], capture_output=True, text=True, check=False)
    diff = subprocess.run(["git", "-C", str(repo_root), "diff", "--stat"], capture_output=True, text=True, check=False)
    changed = [line for line in st.stdout.splitlines() if line.strip()]
    return {"dirty": bool(changed), "files": changed, "diff_stat": diff.stdout.strip()}
