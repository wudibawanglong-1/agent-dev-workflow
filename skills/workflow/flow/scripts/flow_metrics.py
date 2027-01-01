#!/usr/bin/env python3
"""Stateless delivery-quality metrics collector & Feishu Base syncer for /flow.

Implements Option A (2nd Base table `交付度量` + 0-Token local multi-source aggregation):
- `ensure-table`: Idempotently finds or creates the `交付度量` table in the configured
  Feishu Base and persists `metrics_table_id` back into local `feishu.json`.
- `collect`: 0-Token read-only aggregation across `orch-metrics` SQLite, `dev-flywheel`
  SQLite (`pushbacks`), `/tmp/orch-*` `review-loop` ledgers, and `agent-dev-workflow` HEAD SHA.
- `sync`: Idempotently upserts 1 row per `deliverable_id` into `交付度量` on `TESTING` / `CLOSED`,
  preserving previously captured `/tmp` review metrics when `/flow close` runs days later.
- `summary`: Aggregates delivery quality KPIs (first-pass test rate, hotfix avg, prod defects,
  review fix vs false-positive rate, human pushbacks, cost, and `workflow_sha` A/B breakdown).
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
WORKFLOW_REPO_ROOT = SCRIPT_DIR.parents[3]


def _load_sibling(name: str, path: Path):
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


flow_feishu = _load_sibling("flow_feishu", SCRIPT_DIR / "flow_feishu.py")
orch_stats = _load_sibling(
    "orch_stats",
    WORKFLOW_REPO_ROOT / "skills/workflow/orchestrator/scripts/orch_stats.py",
)

DEFAULT_METRICS_TABLE_NAME = "交付度量"
LEDGER_DECISION_RE = re.compile(r"`(FIX|SIMPLIFY|WONT_FIX)`")
DEFAULT_METRICS_LARK_TIMEOUT_SEC = float(os.environ.get("FLOW_METRICS_LARK_TIMEOUT_SEC", "12"))
DEFAULT_METRICS_DEADLINE_SEC = float(os.environ.get("FLOW_METRICS_DEADLINE_SEC", "25"))

METRICS_TABLE_FIELDS: list[dict[str, Any]] = [
    {"name": "deliverable_id", "type": "text", "description": "独立发版交付单元唯一键（与需求台账 1:1 对齐）"},
    {"name": "title", "type": "text", "description": "交付单元短标题"},
    {
        "name": "stage",
        "type": "select",
        "multiple": False,
        "options": [
            {"name": "TESTING", "hue": "Blue", "lightness": "Lighter"},
            {"name": "CLOSED", "hue": "Green", "lightness": "Light"},
        ],
    },
    {"name": "workflow_sha", "type": "text", "description": "执行该需求时的 agent-dev-workflow 短 SHA（改版前后 A/B 对比锚点）"},
    {"name": "hotfix_count", "type": "number", "style": {"type": "plain", "precision": 0}, "description": "提测后打回热修次数（0 = 一次提测通过）"},
    {
        "name": "prod_verdict",
        "type": "select",
        "multiple": False,
        "options": [
            {"name": "PENDING", "hue": "Gray", "lightness": "Lighter"},
            {"name": "GREEN", "hue": "Green", "lightness": "Light"},
            {"name": "YELLOW", "hue": "Orange", "lightness": "Lighter"},
            {"name": "RED", "hue": "Red", "lightness": "Light"},
        ],
    },
    {"name": "prod_defects", "type": "number", "style": {"type": "plain", "precision": 0}, "description": "线上观测期逃逸缺陷数"},
    {"name": "review_fixes", "type": "number", "style": {"type": "plain", "precision": 0}, "description": "终审/方案审采纳修复真问题数（FIX + SIMPLIFY）"},
    {"name": "review_fp_rate", "type": "number", "style": {"type": "plain", "precision": 2, "percentage": True}, "description": "审查假阳性率 WONT_FIX / (FIX + SIMPLIFY + WONT_FIX)"},
    {"name": "self_caught_fails", "type": "number", "style": {"type": "plain", "precision": 0}, "description": "提测前编码验收 / L1 / L2 自检拦截并修复的失败轮次"},
    {"name": "human_pushbacks", "type": "number", "style": {"type": "plain", "precision": 0}, "description": "人工纠偏与 FUSE 决策熔断次数"},
    {"name": "env_blocks", "type": "number", "style": {"type": "plain", "precision": 0}, "description": "外部环境/权限 BLOCKED 次数（单列剥离不扣框架质量分）"},
    {"name": "exec_minutes", "type": "number", "style": {"type": "plain", "precision": 1}, "description": "CLI 纯执行总时长（分钟）"},
    {"name": "total_k_tokens", "type": "number", "style": {"type": "plain", "precision": 1}, "description": "端到端总消耗（千 Token）"},
    {"name": "记录日期", "type": "datetime"},
]


def _config_candidates() -> list[Path]:
    env_cfg = os.environ.get("FLOW_CONFIG", "").strip()
    if env_cfg:
        return [Path(env_cfg).expanduser()]
    return [
        Path.home() / ".config/agent-flow/feishu.json",
        Path.home() / ".config/agent-req/feishu.json",
    ]


def _load_config_with_path() -> tuple[Path, dict[str, Any]]:
    cands = _config_candidates()
    for p in cands:
        if p.is_file():
            return p, json.loads(p.read_text(encoding="utf-8"))
    raise RuntimeError(f"Flow config not found in: {[str(p) for p in cands]}")


def _persist_metrics_table_to_configs(base_token: str, table_id: str, table_name: str) -> list[str]:
    updated_paths: list[str] = []
    for p in _config_candidates():
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("base_token") != base_token:
            continue
        if data.get("metrics_table_id") == table_id and data.get("metrics_table_name") == table_name:
            continue
        data["metrics_table_id"] = table_id
        data["metrics_table_name"] = table_name
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        updated_paths.append(str(p))
    return updated_paths


def _list_base_tables(base_token: str) -> list[dict[str, Any]]:
    res = flow_feishu._run_lark(["base", "+table-list", "--base-token", base_token, "--json"])
    data = res.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("tables", "items", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def ensure_metrics_table(cfg: dict[str, Any], table_name: str | None = None, persist: bool = True) -> dict[str, Any]:
    base_token = cfg["base_token"]
    want_name = (table_name or cfg.get("metrics_table_name") or DEFAULT_METRICS_TABLE_NAME).strip()
    configured_id = str(cfg.get("metrics_table_id") or "").strip()

    tables = _list_base_tables(base_token)
    for t in tables:
        tid = str(t.get("table_id") or t.get("id") or "").strip()
        tname = str(t.get("name") or "").strip()
        if (configured_id and tid == configured_id) or (tname == want_name and tid):
            if persist:
                _persist_metrics_table_to_configs(base_token, tid, tname or want_name)
            return {"created": False, "table_id": tid, "table_name": tname or want_name}

    res = flow_feishu._run_lark([
        "base", "+table-create",
        "--base-token", base_token,
        "--name", want_name,
        "--fields", json.dumps(METRICS_TABLE_FIELDS, ensure_ascii=False),
        "--json",
    ])
    tdata = res.get("data") or {}
    if isinstance(tdata.get("table"), dict):
        tdata = tdata["table"]
    tid = str(tdata.get("table_id") or tdata.get("id") or "").strip()
    if not tid:
        # Re-list once if create response wrapped table ID differently
        for t in _list_base_tables(base_token):
            if str(t.get("name") or "").strip() == want_name:
                tid = str(t.get("table_id") or t.get("id") or "").strip()
                break
    if not tid:
        raise RuntimeError(f"Created metrics table {want_name!r} but could not resolve table_id")
    if persist:
        _persist_metrics_table_to_configs(base_token, tid, want_name)
    return {"created": True, "table_id": tid, "table_name": want_name}


def _current_workflow_sha(repo_root: Path = WORKFLOW_REPO_ROOT) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short=7", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "unknown"


def _scan_review_ledgers(deliverable_id: str, extra_ledgers: list[Path] | None = None) -> tuple[int, int]:
    """Return (fixes_count, wont_fix_count) across local review-loop ledgers for deliverable_id."""
    paths: list[Path] = []
    if extra_ledgers:
        paths.extend(p for p in extra_ledgers if p.is_file())
    tmp_root = Path("/tmp")
    if tmp_root.is_dir():
        for orch_dir in sorted(tmp_root.glob(f"orch-{deliverable_id}*")):
            if orch_dir.is_dir():
                paths.extend(sorted(orch_dir.glob("review-loop*/ledger.md")))
    seen: set[Path] = set()
    fixes = 0
    wont_fix = 0
    for p in paths:
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        text = rp.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            # Only count markdown table rows or bulleted decision lines, skipping template headers
            if "判定标准" in line or "单审 `P2` 快速剪枝" in line or "禁重提" in line:
                continue
            for m in LEDGER_DECISION_RE.finditer(line):
                dec = m.group(1)
                if dec in ("FIX", "SIMPLIFY"):
                    fixes += 1
                elif dec == "WONT_FIX":
                    wont_fix += 1
    return fixes, wont_fix


def _query_flywheel_pushbacks(
    deliverable_id: str,
    req_id: str | None = None,
    branches: list[str] | None = None,
    flywheel_db: Path | None = None,
) -> int:
    """Read-only lookup of user pushbacks for matching combat runs in dev-flywheel state.sqlite."""
    db = flywheel_db or Path(
        os.environ.get("DEV_FLYWHEEL_STATE_DIR", Path.home() / ".local/state/dev-flywheel")
    ) / "state.sqlite"
    if not db.is_file():
        return 0
    needles = {deliverable_id}
    if req_id and req_id.strip():
        needles.add(req_id.strip())
    for br in branches or []:
        if br and br != "-":
            needles.add(br)
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT workflow_key, signals_json FROM runs WHERE origin = 'combat'"
        ).fetchall()
        conn.close()
    except Exception:
        return 0

    total_pb = 0
    for wf_key, sig_raw in rows:
        wf = str(wf_key or "")
        if not wf or not any(n in wf for n in needles):
            continue
        try:
            sig = json.loads(sig_raw or "{}")
        except Exception:
            continue
        total_pb += len(sig.get("pushbacks") or [])
    return total_pb


def _metrics_row_to_dict(data: dict[str, Any], index: int = 0) -> dict[str, Any]:
    fields = data.get("fields") or []
    rows = data.get("data") or []
    ids = data.get("record_id_list") or []
    row = rows[index]
    out: dict[str, Any] = {"record_id": ids[index] if index < len(ids) else None}
    for k, v in zip(fields, row):
        if k in ("stage", "prod_verdict") and isinstance(v, list):
            out[k] = v[0] if v else None
        else:
            out[k] = v
    return out


def _get_metrics_record(base_token: str, metrics_table_id: str, deliverable_id: str) -> dict[str, Any] | None:
    flt = json.dumps(
        {"logic": "and", "conditions": [["deliverable_id", "==", deliverable_id]]},
        ensure_ascii=False,
    )
    res = flow_feishu._run_lark([
        "base", "+record-list",
        "--base-token", base_token,
        "--table-id", metrics_table_id,
        "--filter-json", flt,
        "--json",
    ])
    rows = (res.get("data") or {}).get("data") or []
    if not rows:
        return None
    return _metrics_row_to_dict(res["data"], 0)


def _list_metrics_records(base_token: str, metrics_table_id: str, limit: int = 200) -> list[dict[str, Any]]:
    res = flow_feishu._run_lark([
        "base", "+record-list",
        "--base-token", base_token,
        "--table-id", metrics_table_id,
        "--limit", str(min(max(1, limit), 200)),
        "--json",
    ])
    data = res.get("data") or {}
    rows = data.get("data") or []
    return [_metrics_row_to_dict(data, i) for i in range(len(rows))]


def _aggregate_deliverable_readonly(deliverable_id: str, db_path: Path | None = None) -> dict[str, Any]:
    """Strictly read-only aggregation of orch-metrics SQLite (no file creation or schema migration)."""
    empty: dict[str, Any] = {
        "deliverable_id": deliverable_id,
        "runs": 0,
        "sessions": 0,
        "ok_runs": 0,
        "failed_runs": 0,
        "duration_minutes": 0.0,
        "total_tokens": 0,
        "agy_tokens": 0,
        "gpt_tokens": 0,
        "carbon_tokens": 0,
    }
    target = orch_stats.resolve_db_path(db_path)
    if not target.is_file():
        return empty
    conn = None
    try:
        conn = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "deliverable_id" not in cols:
            return empty
        run_row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN exit_code = 0 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN exit_code != 0 OR exit_code IS NULL THEN 1 ELSE 0 END), 0),
                   ROUND(COALESCE(SUM(duration_seconds), 0) / 60.0, 1)
            FROM runs
            WHERE deliverable_id = ?
            """,
            (deliverable_id,),
        ).fetchone()
        if not run_row or run_row[0] == 0:
            return empty

        delta_expr = (
            "COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(total_tokens, 0) END), 0) "
            "+ COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(total_tokens, 0) ELSE 0 END), 0)"
            if "tokens_is_delta" in cols
            else "COALESCE(MAX(COALESCE(total_tokens, 0)), 0)"
        )
        sess_rows = conn.execute(
            f"""
            SELECT runner,
                   LOWER(COALESCE(MAX(model), '')) AS model_lc,
                   CASE WHEN session_id IS NOT NULL AND TRIM(session_id) != '' THEN TRIM(session_id) ELSE '__row_' || id END AS sid_key,
                   CASE
                       WHEN runner = 'claude' THEN SUM(COALESCE(total_tokens, 0))
                       ELSE {delta_expr}
                   END AS tot_tok
            FROM runs
            WHERE deliverable_id = ?
            GROUP BY runner, sid_key
            """,
            (deliverable_id,),
        ).fetchall()
        tot_tok = sum(int(r[3] or 0) for r in sess_rows)
        agy_tok = sum(int(r[3] or 0) for r in sess_rows if r[0] == "agy")
        gpt_tok = sum(int(r[3] or 0) for r in sess_rows if r[0] == "gpt")
        carbon_tok = sum(int(r[3] or 0) for r in sess_rows if "carbon" in (r[1] or ""))
        return {
            "deliverable_id": deliverable_id,
            "runs": int(run_row[0]),
            "sessions": len(sess_rows),
            "ok_runs": int(run_row[1]),
            "failed_runs": int(run_row[2]),
            "duration_minutes": float(run_row[3] or 0.0),
            "total_tokens": tot_tok,
            "agy_tokens": agy_tok,
            "gpt_tokens": gpt_tok,
            "carbon_tokens": carbon_tok,
        }
    except Exception:
        return empty
    finally:
        if conn is not None:
            conn.close()


def collect_local_metrics(
    deliverable_id: str,
    *,
    ledger_record: dict[str, Any] | None = None,
    orch_db: Path | None = None,
    flywheel_db: Path | None = None,
    extra_ledgers: list[Path] | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    title = str((ledger_record or {}).get("title") or deliverable_id)
    req_id = str((ledger_record or {}).get("req_id") or "")
    targets = flow_feishu._parse_targets((ledger_record or {}).get("targets"))
    branches = [e["branch"] for e in targets if "repo" in e and e.get("branch")]

    telem = (
        _aggregate_deliverable_readonly(deliverable_id, db_path=orch_db)
        if read_only
        else orch_stats.aggregate_deliverable(deliverable_id, db_path=orch_db)
    )
    fixes, wont_fix = _scan_review_ledgers(deliverable_id, extra_ledgers=extra_ledgers)
    denom = fixes + wont_fix
    fp_rate = round(wont_fix / denom, 4) if denom > 0 else 0.0
    pushbacks = _query_flywheel_pushbacks(
        deliverable_id, req_id=req_id, branches=branches, flywheel_db=flywheel_db
    )

    return {
        "deliverable_id": deliverable_id,
        "title": title,
        "workflow_sha": _current_workflow_sha(),
        "review_fixes": fixes,
        "review_wont_fix": wont_fix,
        "review_fp_rate": fp_rate,
        "self_caught_fails": int(telem.get("failed_runs") or 0),
        "human_pushbacks": pushbacks,
        "exec_minutes": round(float(telem.get("duration_minutes") or 0.0), 1),
        "total_k_tokens": round(int(telem.get("total_tokens") or 0) / 1000.0, 1),
        "carbon_k_tokens": round(int(telem.get("carbon_tokens") or 0) / 1000.0, 1),
    }


def _num(val: Any, default: float = 0.0) -> float:
    if val in (None, ""):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def build_upsert_fields(
    collected: dict[str, Any],
    existing: dict[str, Any] | None,
    args: argparse.Namespace,
) -> dict[str, Any]:
    ex = existing or {}
    stage = (args.stage or ex.get("stage") or "TESTING").upper()

    # Preserve original workflow_sha from TESTING so CLOSED days later doesn't misattribute version
    wf_sha = (
        collected["workflow_sha"]
        if (args.refresh_workflow_sha or not ex.get("workflow_sha"))
        else str(ex["workflow_sha"])
    )

    prev_hotfix = int(_num(ex.get("hotfix_count"), 0))
    if args.hotfix_count is not None:
        hotfix_count = max(0, args.hotfix_count)
    elif args.inc_hotfix:
        hotfix_count = prev_hotfix + 1
    else:
        hotfix_count = prev_hotfix

    if args.prod_verdict is not None:
        prod_verdict = args.prod_verdict.upper()
    elif ex.get("prod_verdict") and ex.get("prod_verdict") != "PENDING":
        prod_verdict = str(ex["prod_verdict"]).upper()
    else:
        prod_verdict = "GREEN" if stage == "CLOSED" else "PENDING"

    prod_defects = (
        max(0, args.prod_defects)
        if args.prod_defects is not None
        else int(_num(ex.get("prod_defects"), 0))
    )

    # Never clobber non-zero TESTING review/token metrics with 0 when /tmp was cleaned before /flow close
    if args.review_fixes is not None:
        review_fixes = max(0, args.review_fixes)
    else:
        review_fixes = max(int(collected["review_fixes"]), int(_num(ex.get("review_fixes"), 0)))

    if args.review_fp_rate is not None:
        review_fp_rate = round(max(0.0, min(1.0, args.review_fp_rate)), 4)
    elif collected["review_fixes"] + collected["review_wont_fix"] > 0:
        review_fp_rate = collected["review_fp_rate"]
    else:
        review_fp_rate = round(_num(ex.get("review_fp_rate"), 0.0), 4)

    self_caught = (
        max(0, args.self_caught_fails)
        if args.self_caught_fails is not None
        else max(int(collected["self_caught_fails"]), int(_num(ex.get("self_caught_fails"), 0)))
    )
    pushbacks = (
        max(0, args.human_pushbacks)
        if args.human_pushbacks is not None
        else max(int(collected["human_pushbacks"]), int(_num(ex.get("human_pushbacks"), 0)))
    )
    env_blocks = (
        max(0, args.env_blocks)
        if args.env_blocks is not None
        else int(_num(ex.get("env_blocks"), 0))
    )
    exec_min = round(max(float(collected["exec_minutes"]), _num(ex.get("exec_minutes"), 0.0)), 1)
    tot_ktok = round(max(float(collected["total_k_tokens"]), _num(ex.get("total_k_tokens"), 0.0)), 1)
    title = args.title or collected.get("title") or ex.get("title") or collected["deliverable_id"]
    rec_date = flow_feishu._normalize_date(args.date or dt.datetime.now().strftime("%Y-%m-%d"))

    return {
        "deliverable_id": collected["deliverable_id"],
        "title": title,
        "stage": [stage],
        "workflow_sha": wf_sha,
        "hotfix_count": hotfix_count,
        "prod_verdict": [prod_verdict],
        "prod_defects": prod_defects,
        "review_fixes": review_fixes,
        "review_fp_rate": review_fp_rate,
        "self_caught_fails": self_caught,
        "human_pushbacks": pushbacks,
        "env_blocks": env_blocks,
        "exec_minutes": exec_min,
        "total_k_tokens": tot_ktok,
        "记录日期": rec_date,
    }


def summarize_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"count": 0, "closed_count": 0, "by_workflow_sha": {}}

    n = len(records)
    closed = [r for r in records if r.get("stage") == "CLOSED"]
    first_pass = sum(1 for r in records if int(_num(r.get("hotfix_count"), 0)) == 0)
    avg_hotfix = round(sum(_num(r.get("hotfix_count"), 0) for r in records) / n, 2)
    prod_defects = sum(int(_num(r.get("prod_defects"), 0)) for r in records)
    green_closed = sum(1 for r in closed if r.get("prod_verdict") == "GREEN")
    avg_fixes = round(sum(_num(r.get("review_fixes"), 0) for r in records) / n, 2)
    avg_fp = round(sum(_num(r.get("review_fp_rate"), 0) for r in records) / n, 4)
    avg_pb = round(sum(_num(r.get("human_pushbacks"), 0) for r in records) / n, 2)
    avg_min = round(sum(_num(r.get("exec_minutes"), 0) for r in records) / n, 1)
    avg_ktok = round(sum(_num(r.get("total_k_tokens"), 0) for r in records) / n, 1)

    by_sha: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        sha = str(r.get("workflow_sha") or "unknown")
        by_sha.setdefault(sha, []).append(r)

    sha_summary: dict[str, Any] = {}
    for sha, grp in by_sha.items():
        gn = len(grp)
        sha_summary[sha] = {
            "count": gn,
            "first_pass_rate": round(sum(1 for r in grp if int(_num(r.get("hotfix_count"), 0)) == 0) / gn, 4),
            "avg_hotfix": round(sum(_num(r.get("hotfix_count"), 0) for r in grp) / gn, 2),
            "prod_defects": sum(int(_num(r.get("prod_defects"), 0)) for r in grp),
            "avg_review_fixes": round(sum(_num(r.get("review_fixes"), 0) for r in grp) / gn, 2),
            "avg_review_fp_rate": round(sum(_num(r.get("review_fp_rate"), 0) for r in grp) / gn, 4),
            "avg_pushbacks": round(sum(_num(r.get("human_pushbacks"), 0) for r in grp) / gn, 2),
            "avg_k_tokens": round(sum(_num(r.get("total_k_tokens"), 0) for r in grp) / gn, 1),
        }

    return {
        "count": n,
        "closed_count": len(closed),
        "first_pass_rate": round(first_pass / n, 4),
        "avg_hotfix": avg_hotfix,
        "prod_green_closed": green_closed,
        "prod_defects_total": prod_defects,
        "avg_review_fixes": avg_fixes,
        "avg_review_fp_rate": avg_fp,
        "avg_human_pushbacks": avg_pb,
        "avg_exec_minutes": avg_min,
        "avg_total_k_tokens": avg_ktok,
        "by_workflow_sha": sha_summary,
    }


def cmd_ensure_table(args: argparse.Namespace) -> int:
    _, cfg = _load_config_with_path()
    info = ensure_metrics_table(cfg, table_name=args.name, persist=not args.no_persist)
    print(json.dumps({"ok": True, **info}, ensure_ascii=False))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    ledger_rec = None
    try:
        _, cfg = _load_config_with_path()
        ledger_rec = flow_feishu._get_record(cfg, args.deliverable_id)
    except Exception:
        pass
    ledgers = [Path(p).expanduser() for p in (args.ledger or [])]
    data = collect_local_metrics(args.deliverable_id, ledger_record=ledger_rec, extra_ledgers=ledgers, read_only=True)
    print(json.dumps({"ok": True, "metrics": data}, ensure_ascii=False, indent=2))
    return 0


def _spawn_post_flow_flywheel(
    deliverable_id: str,
    stage: str,
    fields: dict[str, Any],
    collected: dict[str, Any],
    ledger_rec: dict[str, Any] | None,
) -> bool:
    """Asynchronously trigger 0-Token-gated `dev-flywheel post-flow` without blocking /flow."""
    cli_py = WORKFLOW_REPO_ROOT / "flywheel/cli.py"
    if not cli_py.is_file():
        return False
    log_dir = Path(
        os.environ.get("DEV_FLYWHEEL_STATE_DIR", Path.home() / ".local/state/dev-flywheel")
    ) / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        compact_metrics = {
            **fields,
            "review_wont_fix": collected.get("review_wont_fix", 0),
        }
        cmd = [
            sys.executable,
            str(cli_py),
            "post-flow",
            deliverable_id,
            "--stage",
            stage,
            "--metrics-json",
            json.dumps(compact_metrics, ensure_ascii=False),
            "--deliver",
        ]
        req_id = str((ledger_rec or {}).get("req_id") or "").strip()
        if req_id:
            cmd.extend(["--req-id", req_id])
        for entry in flow_feishu._parse_targets((ledger_rec or {}).get("targets")):
            br = entry.get("branch")
            if "repo" in entry and br and br != "-":
                cmd.extend(["--branch", br])

        with (log_dir / "post-flow.log").open("a", encoding="utf-8") as fh:
            subprocess.Popen(
                cmd,
                stdout=fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        return True
    except Exception:
        return False


def _find_metrics_table_id(cfg: dict[str, Any], table_name: str | None = None) -> str | None:
    """Read-only lookup of existing metrics table_id without creating tables or writing config."""
    base_token = cfg["base_token"]
    want_name = (table_name or cfg.get("metrics_table_name") or DEFAULT_METRICS_TABLE_NAME).strip()
    configured_id = str(cfg.get("metrics_table_id") or "").strip()
    for t in _list_base_tables(base_token):
        tid = str(t.get("table_id") or t.get("id") or "").strip()
        tname = str(t.get("name") or "").strip()
        if (configured_id and tid == configured_id) or (tname == want_name and tid):
            return tid
    return None


def cmd_sync(args: argparse.Namespace) -> int:
    call_timeout = float(os.environ.get("FLOW_METRICS_LARK_TIMEOUT_SEC", str(DEFAULT_METRICS_LARK_TIMEOUT_SEC)))
    total_deadline = float(os.environ.get("FLOW_METRICS_DEADLINE_SEC", str(DEFAULT_METRICS_DEADLINE_SEC)))
    with flow_feishu.lark_timeout_budget(
        call_timeout=call_timeout,
        total_deadline_sec=total_deadline,
    ):
        _, cfg = _load_config_with_path()
        ledger_rec = flow_feishu._get_record(cfg, args.deliverable_id)
        ledgers = [Path(p).expanduser() for p in (args.ledger or [])]
        collected = collect_local_metrics(
            args.deliverable_id,
            ledger_record=ledger_rec,
            extra_ledgers=ledgers,
            read_only=bool(args.dry_run),
        )

        if args.dry_run:
            # Strict read-only dry-run: discover existing table if present, never create table or persist config.
            metrics_tid = _find_metrics_table_id(cfg)
            existing = (
                _get_metrics_record(cfg["base_token"], metrics_tid, args.deliverable_id)
                if metrics_tid
                else None
            )
            fields = build_upsert_fields(collected, existing, args)
            print(json.dumps({
                "ok": True,
                "dry_run": True,
                "table_found": bool(metrics_tid),
                "table_id": metrics_tid,
                "fields": fields,
            }, ensure_ascii=False, indent=2))
            return 0

        tbl = ensure_metrics_table(cfg)
        metrics_tid = tbl["table_id"]
        existing = _get_metrics_record(cfg["base_token"], metrics_tid, args.deliverable_id)
        fields = build_upsert_fields(collected, existing, args)

        if existing and existing.get("record_id"):
            payload = json.dumps({"update_records": {existing["record_id"]: fields}}, ensure_ascii=False)
            flow_feishu._run_lark([
                "base", "+record-batch-update",
                "--base-token", cfg["base_token"],
                "--table-id", metrics_tid,
                "--json", payload,
            ])
            action = "updated"
        else:
            payload = json.dumps({"create_records": [fields]}, ensure_ascii=False)
            flow_feishu._run_lark([
                "base", "+record-batch-create",
                "--base-token", cfg["base_token"],
                "--table-id", metrics_tid,
                "--json", payload,
            ])
            action = "created"

        flywheel_spawned = False
        if not args.no_flywheel:
            stage_val = fields["stage"][0] if isinstance(fields.get("stage"), list) and fields["stage"] else "TESTING"
            flywheel_spawned = _spawn_post_flow_flywheel(
                args.deliverable_id, stage_val, fields, collected, ledger_rec
            )

        print(json.dumps({
            "ok": True,
            "action": action,
            "table_id": metrics_tid,
            "flywheel_spawned": flywheel_spawned,
            "fields": fields,
        }, ensure_ascii=False))
        return 0


def cmd_summary(args: argparse.Namespace) -> int:
    _, cfg = _load_config_with_path()
    metrics_tid = str(cfg.get("metrics_table_id") or "").strip()
    if not metrics_tid:
        for t in _list_base_tables(cfg["base_token"]):
            if str(t.get("name") or "").strip() == (cfg.get("metrics_table_name") or DEFAULT_METRICS_TABLE_NAME):
                metrics_tid = str(t.get("table_id") or t.get("id") or "").strip()
                break
    if not metrics_tid:
        out = {"ok": True, "table_found": False, "summary": summarize_records([])}
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("Metrics table not initialized yet (run `flow_metrics.py ensure-table`).")
        return 0

    recs = _list_metrics_records(cfg["base_token"], metrics_tid, limit=args.limit)
    summary = summarize_records(recs)
    if args.as_json:
        print(json.dumps({"ok": True, "table_found": True, "table_id": metrics_tid, "summary": summary}, ensure_ascii=False, indent=2))
        return 0

    if summary["count"] == 0:
        print("交付度量表暂无记录。")
        return 0
    print(
        f"交付质量大盘（共 {summary['count']} 单，已结项 {summary['closed_count']} 单）：\n"
        f"- 一次提测通过率：{summary['first_pass_rate'] * 100:.1f}% | 平均提测后热修：{summary['avg_hotfix']} 次\n"
        f"- 线上绿灯结项：{summary['prod_green_closed']}/{summary['closed_count']} | 线上逃逸缺陷：{summary['prod_defects_total']} 个\n"
        f"- 左移终审平均修复：{summary['avg_review_fixes']} 项 | 平均审查假阳性率：{summary['avg_review_fp_rate'] * 100:.1f}%\n"
        f"- 平均人工纠偏：{summary['avg_human_pushbacks']} 次 | 平均耗时：{summary['avg_exec_minutes']}m | 平均消耗：{summary['avg_total_k_tokens']} kTok"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Stateless delivery-quality metrics collector & Feishu Base syncer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ens = sub.add_parser("ensure-table", help="Idempotently create `交付度量` table in Feishu Base")
    p_ens.add_argument("--name", default=None, help="Override table name (default: 交付度量)")
    p_ens.add_argument("--no-persist", action="store_true", help="Do not write metrics_table_id back to feishu.json")
    p_ens.set_defaults(func=cmd_ensure_table)

    p_col = sub.add_parser("collect", help="0-Token local read-only metrics preview for deliverable_id")
    p_col.add_argument("deliverable_id")
    p_col.add_argument("--ledger", action="append", default=[], help="Extra review-loop ledger.md paths")
    p_col.set_defaults(func=cmd_collect)

    p_syn = sub.add_parser("sync", help="Collect & upsert deliverable quality row into Feishu `交付度量` table")
    p_syn.add_argument("deliverable_id")
    p_syn.add_argument("--stage", choices=["TESTING", "CLOSED"], default=None)
    p_syn.add_argument("--title", default=None)
    p_syn.add_argument("--hotfix-count", type=int, default=None)
    p_syn.add_argument("--inc-hotfix", action="store_true", help="Increment hotfix_count by 1 (Delta Re-verify)")
    p_syn.add_argument("--prod-verdict", choices=["PENDING", "GREEN", "YELLOW", "RED"], default=None)
    p_syn.add_argument("--prod-defects", type=int, default=None)
    p_syn.add_argument("--review-fixes", type=int, default=None)
    p_syn.add_argument("--review-fp-rate", type=float, default=None, help="0.0..1.0 ratio")
    p_syn.add_argument("--self-caught-fails", type=int, default=None)
    p_syn.add_argument("--human-pushbacks", type=int, default=None)
    p_syn.add_argument("--env-blocks", type=int, default=None)
    p_syn.add_argument("--date", default=None, help="YYYY-MM-DD")
    p_syn.add_argument("--ledger", action="append", default=[], help="Extra review-loop ledger.md paths")
    p_syn.add_argument("--refresh-workflow-sha", action="store_true")
    p_syn.add_argument("--no-flywheel", action="store_true", help="Skip async post-flow flywheel check")
    p_syn.add_argument("--best-effort", action="store_true", help="Fail-open sidecar mode: return exit 0 on sync warning so main /flow delivery is never blocked")
    p_syn.add_argument("--dry-run", action="store_true")
    p_syn.set_defaults(func=cmd_sync)

    p_sum = sub.add_parser("summary", help="Aggregate delivery quality KPIs across `交付度量` table")
    p_sum.add_argument("--limit", type=int, default=100)
    p_sum.add_argument("--json", dest="as_json", action="store_true")
    p_sum.set_defaults(func=cmd_summary)

    args = parser.parse_args()
    call_timeout = float(os.environ.get("FLOW_METRICS_LARK_TIMEOUT_SEC", str(DEFAULT_METRICS_LARK_TIMEOUT_SEC)))
    total_deadline = float(os.environ.get("FLOW_METRICS_DEADLINE_SEC", str(DEFAULT_METRICS_DEADLINE_SEC)))
    try:
        with flow_feishu.lark_timeout_budget(
            call_timeout=call_timeout,
            total_deadline_sec=total_deadline,
        ):
            return args.func(args)
    except Exception as exc:
        if getattr(args, "best_effort", False):
            print(json.dumps({"ok": False, "best_effort": True, "warning": str(exc)}, ensure_ascii=False))
            return 0
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
