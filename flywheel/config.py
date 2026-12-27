"""Centralized paths, manifest metadata, and local non-git config for dev-flywheel."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Set

REPO_ROOT = Path(os.environ.get("DEV_WORKFLOW_REPO", Path(__file__).resolve().parent.parent)).resolve()
HOME = Path.home()
CONFIG_DIR = HOME / ".config/dev-flywheel"
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_DIR = Path(os.environ.get("DEV_FLYWHEEL_STATE_DIR", HOME / ".local/state/dev-flywheel")).resolve()
DB_PATH = STATE_DIR / "state.sqlite"
RUNTIME_DIR = STATE_DIR / "runtime"
WORKTREES_DIR = STATE_DIR / "worktrees"
EVIDENCE_DIR = STATE_DIR / "evidence"
LOGS_DIR = STATE_DIR / "logs"

AGY_UI_BRAIN = HOME / ".gemini/antigravity/brain"
AGY_CLI_BRAIN = HOME / ".gemini/antigravity-cli/brain"
CODEX_SESSIONS = HOME / ".codex/sessions"
DEFAULT_ORCH_METRICS_SUBPATH = Path(".local/share/agent-orch/metrics.sqlite")
LEGACY_ORCH_METRICS_DB = Path("/tmp/orch-metrics.sqlite")


def resolve_orch_metrics_db(
    *,
    env_value: Optional[str] = None,
    home: Optional[Path] = None,
    legacy_path: Path = LEGACY_ORCH_METRICS_DB,
) -> Path:
    """Resolve orch-metrics SQLite path strictly read-only without write side-effects."""
    raw = os.environ.get("ORCH_METRICS_DB", "") if env_value is None else env_value
    raw = raw.strip()
    if raw:
        return Path(raw).expanduser()

    base_home = Path.home() if home is None else home
    default_path = base_home / DEFAULT_ORCH_METRICS_SUBPATH
    if default_path.exists():
        return default_path
    if legacy_path.is_file():
        return legacy_path
    return default_path


ORCH_METRICS_DB = resolve_orch_metrics_db()

STAGE_BY_SKILL: Dict[str, str] = {
    "prd-to-design": "Design",
    "design-doc-impl": "Design",
    "design-doc-spec": "Design",
    "grilling": "Design",
    "codebase-design": "Design",
    "orchestrator": "Implementation",
    "agy": "Implementation",
    "gpt": "Implementation",
    "integration-test": "Verification",
    "env-verify": "Verification",
    "review-loop": "Review",
    "release-doc": "Release",
    "release-watch": "Release",
    "flow": "Delivery",
}


@dataclass(frozen=True)
class AppConfig:
    repo_root: Path = REPO_ROOT
    state_dir: Path = STATE_DIR
    db_path: Path = DB_PATH
    feishu_user_open_id: str = ""
    feishu_wiki_doc: str = ""
    lark_cli_bin: str = "/opt/homebrew/bin/lark-cli"
    max_daily_roots: int = 3
    eval_timeout_sec: int = 1200
    cooldown_days: int = 30
    watch_samples: int = 3
    watch_days: int = 21
    idle_settle_minutes: int = 60


def load_manifest(repo_root: Path = REPO_ROOT) -> dict:
    return json.loads((repo_root / "manifest.json").read_text(encoding="utf-8"))


def core_eval_skills(repo_root: Path = REPO_ROOT) -> Set[str]:
    m = load_manifest(repo_root)
    return {k for k, v in m.get("skills", {}).items() if v.get("evaluate")}


def load_config(config_file: Path = CONFIG_FILE) -> AppConfig:
    if not config_file.exists():
        return AppConfig()
    raw = json.loads(config_file.read_text(encoding="utf-8"))
    return AppConfig(
        repo_root=Path(raw.get("repo_root", str(REPO_ROOT))).expanduser().resolve(),
        state_dir=Path(raw.get("state_dir", str(STATE_DIR))).expanduser().resolve(),
        db_path=Path(raw.get("db_path", str(DB_PATH))).expanduser().resolve(),
        feishu_user_open_id=str(raw.get("feishu_user_open_id", "")).strip(),
        feishu_wiki_doc=str(raw.get("feishu_wiki_doc", "")).strip(),
        lark_cli_bin=str(raw.get("lark_cli_bin", "/opt/homebrew/bin/lark-cli")).strip(),
        max_daily_roots=int(raw.get("max_daily_roots", 3)),
        eval_timeout_sec=int(raw.get("eval_timeout_sec", 1200)),
        cooldown_days=int(raw.get("cooldown_days", 30)),
        watch_samples=int(raw.get("watch_samples", 3)),
        watch_days=int(raw.get("watch_days", 21)),
        idle_settle_minutes=int(raw.get("idle_settle_minutes", 60)),
    )


def ensure_state_dirs(cfg: AppConfig) -> None:
    for d in (
        cfg.state_dir,
        cfg.state_dir / "evidence",
        cfg.state_dir / "evaluations",
        cfg.state_dir / "worktrees",
        cfg.state_dir / "logs",
        cfg.state_dir / "runtime/codex",
        cfg.state_dir / "runtime/agy",
        cfg.state_dir / "runtime/tmp",
        cfg.state_dir / "runtime/telemetry",
    ):
        d.mkdir(parents=True, exist_ok=True)
