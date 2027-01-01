"""Physically-isolated headless evaluator adapter (MVP: Codex read-only ephemeral)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

from flywheel.config import AppConfig, HOME
from flywheel.state import StateStore


@dataclass
class EvalResult:
    ok: bool
    decision: str = "no_action"
    target: str = ""
    root_cause: str = ""
    fix_layer: str = "L0"
    confidence: str = "low"
    hypothesis: str = ""
    counter_risk: str = ""
    primary_metric: str = ""
    guardrail_metric: str = ""
    summary: str = ""
    edits: List[Dict[str, str]] = field(default_factory=list)
    new_files: List[Dict[str, str]] = field(default_factory=list)
    failure_kind: str = "ok"
    raw_error: str = ""


class Evaluator(Protocol):
    """Extensible evaluator interface (MVP: CodexIsolatedEvaluator; future: AgyIsolatedEvaluator)."""

    def evaluate(self, dossier_md: str, *, context_files: Optional[List[str]] = None) -> EvalResult: ...


def prepare_isolated_codex_home(cfg: AppConfig) -> Path:
    """Create isolated CODEX_HOME symlinking only auth/config so zero eval sessions leak into ~/.codex."""
    iso = cfg.state_dir / "runtime/codex"
    iso.mkdir(parents=True, exist_ok=True)
    for fname in ("auth.json", "config.toml"):
        src = HOME / ".codex" / fname
        dst = iso / fname
        if src.is_file() and not dst.exists():
            dst.symlink_to(src)
    return iso


def parse_eval_json(raw_text: str) -> EvalResult:
    """Extract and validate strict JSON decision payload from evaluator output."""
    text = raw_text.strip()
    data: Any
    try:
        # Always try parsing the complete response first so embedded Markdown fences inside JSON strings are never stripped.
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        # Fall back to outer Markdown code fence (greedy match so nested fences inside JSON strings survive), then {...} slice.
        m = re.search(r"```(?:json)?\s*([\s\S]*)\s*```", text)
        candidate = m.group(1).strip() if m else text
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            start = candidate.find("{")
            end = candidate.rfind("}")
            if start == -1 or end <= start:
                return EvalResult(ok=False, failure_kind="schema_error", raw_error=f"invalid_json:{exc}")
            try:
                data = json.loads(candidate[start : end + 1])
            except json.JSONDecodeError as exc2:
                return EvalResult(ok=False, failure_kind="schema_error", raw_error=f"invalid_json:{exc2}")
    if not isinstance(data, dict):
        return EvalResult(ok=False, failure_kind="schema_error", raw_error=f"non_object_json:{type(data).__name__}")

    decision = str(data.get("decision") or "no_action")
    if decision not in {"no_action", "observe", "propose"}:
        return EvalResult(ok=False, failure_kind="schema_error", raw_error=f"invalid_decision:{decision}")

    edits = data.get("edits") or []
    new_files = data.get("new_files") or []
    if not isinstance(edits, list) or not isinstance(new_files, list):
        return EvalResult(ok=False, failure_kind="schema_error", raw_error="edits_or_new_files_not_list")
    if decision == "propose" and not (edits or new_files):
        return EvalResult(ok=False, failure_kind="schema_error", raw_error="propose_without_patch")

    return EvalResult(
        ok=True,
        decision=decision,
        target=str(data.get("target") or "").strip(),
        root_cause=re.sub(r"[^a-z0-9_-]+", "_", str(data.get("root_cause") or "general").lower()).strip("_") or "general",
        fix_layer=str(data.get("fix_layer") or "L0").strip(),
        confidence=str(data.get("confidence") or "medium").strip(),
        hypothesis=str(data.get("hypothesis") or "").strip(),
        counter_risk=str(data.get("counter_risk") or "").strip(),
        primary_metric=str(data.get("primary_metric") or "").strip(),
        guardrail_metric=str(data.get("guardrail_metric") or "").strip(),
        summary=str(data.get("summary") or "").strip(),
        edits=[
            {"path": str(e["path"]), "find": str(e["find"]), "replace": str(e["replace"])}
            for e in edits
            if isinstance(e, dict) and {"path", "find", "replace"} <= set(e)
        ],
        new_files=[
            {"path": str(f["path"]), "content": str(f["content"])}
            for f in new_files
            if isinstance(f, dict) and {"path", "content"} <= set(f)
        ],
    )


class CodexIsolatedEvaluator:
    """Runs GPT via run_gpt.sh in a strictly isolated, read-only, ephemeral sandbox."""

    def __init__(self, cfg: AppConfig, store: StateStore, *, model: str = "gpt-6.3-astra", effort: str = "medium") -> None:
        self.cfg = cfg
        self.store = store
        self.model = model
        self.effort = effort

    def build_env(self) -> Dict[str, str]:
        iso_codex = prepare_isolated_codex_home(self.cfg)
        telem_dir = self.cfg.state_dir / "runtime/telemetry"
        tmp_dir = self.cfg.state_dir / "runtime/tmp"
        telem_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        env = {
            "HOME": str(HOME),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + str(HOME / ".local/bin"),
            "CODEX_HOME": str(iso_codex),
            "ORCH_METRICS_DB": str(telem_dir / "eval-metrics.sqlite"),
            "GPT_USAGE_LEDGER": str(telem_dir / "eval-gpt.tsv"),
            "TMPDIR": str(tmp_dir),
            "SKIP_JAVA_QUALITY_HOOK": "1",
            "FLYWHEEL_EVAL_RUN": "1",
        }
        return env

    def evaluate(self, dossier_md: str, *, context_files: Optional[List[str]] = None) -> EvalResult:
        eval_id = f"eval-{uuid.uuid4().hex[:12]}"
        self.store.register_evaluation_run("codex", eval_id)

        prompt_tpl = (self.cfg.repo_root / "flywheel/prompts/daily_eval.md").read_text(encoding="utf-8")
        files_hint = ""
        if context_files:
            files_hint = "\n## 允许只读核对的仓库源码路径\n" + "\n".join(f"- `{p}`" for p in context_files) + "\n"
        full_prompt = f"{prompt_tpl}\n{files_hint}\n## 脱敏执行档案\n\n{dossier_md}\n"

        run_gpt = self.cfg.repo_root / "skills/agents/gpt/scripts/run_gpt.sh"
        timeout_min = max(1, self.cfg.eval_timeout_sec // 60)
        cmd = [
            str(run_gpt),
            "--model", self.model,
            "--effort", self.effort,
            "--sandbox", "read-only",
            "--ephemeral",
            "--skip-java-hook",
            "--tag", "flywheel-eval",
            "--timeout", f"{timeout_min}m",
            "--cwd", str(self.cfg.repo_root),
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=full_prompt,
                text=True,
                capture_output=True,
                env=self.build_env(),
                timeout=self.cfg.eval_timeout_sec + 30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return EvalResult(ok=False, failure_kind="timeout", raw_error="evaluator_subprocess_timeout")

        kv: Dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()

        if kv.get("session_id"):
            self.store.register_evaluation_run("codex", kv["session_id"])

        failure_kind = kv.get("failure_kind", "error" if proc.returncode != 0 else "ok")
        result_file = Path(kv["result_file"]) if kv.get("result_file") else None
        if proc.returncode != 0 or not result_file or not result_file.is_file():
            return EvalResult(
                ok=False,
                failure_kind=failure_kind,
                raw_error=(proc.stderr or proc.stdout)[:400],
            )
        return parse_eval_json(result_file.read_text(encoding="utf-8", errors="replace"))
