#!/usr/bin/env python3
"""Read-only 3-tier repo capability resolver for /flow (stdlib-only, stateless).

Priority: <repo>/.agent-flow.json > <feishu.json> repo_profiles[<repo_name>] > <feishu.json> adapters.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ENUM_FIELDS = {
    "worktree_strategy": ("ephemeral", frozenset({"ephemeral", "shared-build-cache", "serial"})),
    "delivery_exit": ("TESTING", frozenset({"TESTING", "VERIFIED"})),
}
ALLOWED_LAYER_KEYS = frozenset({
    "stack",
    "profile_doc",
    "worktree_strategy",
    "build_check",
    "test_paths",
    "human_gates",
    "delivery_exit",
    "inherit_global_adapters",
    "adapters",
})
CROSS_STACK_GLOBAL_ADAPTERS = frozenset({"test_dir_root", "review_loop_skill", "qa_cases_skill"})
JAVA_BUILD_MARKERS = ("pom.xml", "build.gradle", "build.gradle.kts")
PROFILES_DIR = Path(__file__).resolve().parents[1] / "references/profiles"


class ProfileError(ValueError):
    """Raised on invalid JSON or schema violations (fail-closed)."""


def _is_none(val: Any) -> bool:
    return val is None or (isinstance(val, str) and val.strip().lower() == "none")


def _load_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProfileError(f"Failed to read JSON from {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def _find_global_config(explicit_config: str | None) -> Path | None:
    if explicit_config:
        path = Path(explicit_config).expanduser()
        if not path.is_file():
            raise ProfileError(f"Config file not found: {path}")
        return path
    env_cfg = os.environ.get("FLOW_CONFIG", "").strip()
    candidates = [Path(env_cfg).expanduser()] if env_cfg else [
        Path.home() / ".config/agent-flow/feishu.json",
        Path.home() / ".config/agent-req/feishu.json",
    ]
    return next((p for p in candidates if p.is_file()), None)


def _apply_layer(
    meta: dict[str, Any],
    repo_adapters: dict[str, Any],
    explicit_fields: set[str],
    layer: dict[str, Any],
    src: str,
) -> None:
    unknown = sorted(set(layer) - ALLOWED_LAYER_KEYS)
    if unknown:
        raise ProfileError(f"{src}: unknown top-level field(s): {', '.join(unknown)}")
    if "stack" in layer:
        val = layer["stack"]
        if val is not None and not (isinstance(val, str) and val.strip()):
            raise ProfileError(f"{src}: 'stack' must be a non-empty string")
        meta["stack"] = "default" if val is None else val.strip()
        explicit_fields.add("stack")
    if "inherit_global_adapters" in layer:
        val = layer["inherit_global_adapters"]
        if val is not None and not isinstance(val, bool):
            raise ProfileError(f"{src}: 'inherit_global_adapters' must be a boolean or null")
        meta["inherit_global_adapters"] = val
        explicit_fields.add("inherit_global_adapters")
    for field in ("profile_doc", "build_check"):
        if field in layer:
            val = layer[field]
            if _is_none(val):
                meta[field] = None
            elif isinstance(val, str) and val.strip():
                rel = val.strip()
                if field == "profile_doc":
                    if rel.startswith("profiles/"):
                        rel = rel[len("profiles/"):]
                    if Path(rel).is_absolute() or ".." in Path(rel).parts:
                        raise ProfileError(f"{src}: 'profile_doc' must be a safe relative path: {rel!r}")
                    if not (PROFILES_DIR / rel).is_file():
                        raise ProfileError(f"{src}: 'profile_doc' file not found under references/profiles/: {rel!r}")
                meta[field] = rel
            else:
                raise ProfileError(f"{src}: '{field}' must be a non-empty string or null")
            explicit_fields.add(field)
    for field, (default, allowed) in ENUM_FIELDS.items():
        if field in layer:
            val = layer[field]
            if val is not None and not (isinstance(val, str) and val in allowed):
                raise ProfileError(f"{src}: invalid '{field}' {val!r}; expected {sorted(allowed)}")
            meta[field] = default if val is None else val
            explicit_fields.add(field)
    for field in ("test_paths", "human_gates"):
        if field in layer:
            val = layer[field]
            if val is not None and not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
                raise ProfileError(f"{src}: '{field}' must be a list of strings")
            meta[field] = [] if val is None else list(val)
            explicit_fields.add(field)
    if "adapters" in layer and layer["adapters"] is not None:
        if not isinstance(layer["adapters"], dict):
            raise ProfileError(f"{src}: 'adapters' must be a JSON object")
        repo_adapters.update(layer["adapters"])


def _normalize_adapters(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str], list[str]]:
    adapters: dict[str, Any] = {}
    disabled: list[str] = []
    human_gates: list[str] = []
    for k, v in raw.items():
        if _is_none(v):
            adapters[k] = None
            disabled.append(k)
        elif isinstance(v, str) and v.strip().lower() == "human_gate":
            adapters[k] = {"mode": "human_gate"}
            human_gates.append(k)
        elif isinstance(v, dict) and isinstance(v.get("mode"), str) and v["mode"].strip().lower() == "human_gate":
            adapters[k] = {**v, "mode": "human_gate"}
            human_gates.append(k)
        else:
            adapters[k] = v
    return adapters, sorted(disabled), sorted(human_gates)


def resolve_profile(
    repo: str | Path = ".", repo_name: str | None = None, config_path: str | None = None
) -> dict[str, Any]:
    """Resolve effective repo capabilities across the 3-tier hierarchy."""
    repo_dir = Path(repo).expanduser().resolve()
    if not repo_dir.is_dir():
        raise ProfileError(f"Repository directory not found: {repo_dir}")
    eff_name = repo_name.strip() if repo_name and repo_name.strip() else repo_dir.name
    meta: dict[str, Any] = {
        "stack": "default", "profile_doc": None, "worktree_strategy": "ephemeral",
        "build_check": None, "test_paths": [], "human_gates": [], "delivery_exit": "TESTING",
        "inherit_global_adapters": None,
    }
    global_adapters: dict[str, Any] = {}
    repo_adapters: dict[str, Any] = {}
    explicit_fields: set[str] = set()
    sources: list[dict[str, str]] = []

    cfg_path = _find_global_config(config_path)
    if cfg_path is not None:
        cfg = _load_json_dict(cfg_path)
        if "adapters" in cfg and cfg["adapters"] is not None:
            if not isinstance(cfg["adapters"], dict):
                raise ProfileError(f"{cfg_path}: 'adapters' must be a JSON object")
            global_adapters.update(cfg["adapters"])
            sources.append({"layer": "global_adapters", "path": str(cfg_path)})
        profiles = cfg.get("repo_profiles")
        if profiles is not None:
            if not isinstance(profiles, dict):
                raise ProfileError(f"{cfg_path}: 'repo_profiles' must be a JSON object")
            if eff_name in profiles:
                prof = profiles[eff_name]
                if not isinstance(prof, dict):
                    raise ProfileError(f"{cfg_path}: repo_profiles[{eff_name!r}] must be a JSON object")
                _apply_layer(meta, repo_adapters, explicit_fields, prof, f"{cfg_path}#repo_profiles[{eff_name}]")
                sources.append({"layer": "repo_profile", "path": str(cfg_path), "repo_name": eff_name})

    repo_file = repo_dir / ".agent-flow.json"
    if repo_file.is_file():
        _apply_layer(meta, repo_adapters, explicit_fields, _load_json_dict(repo_file), str(repo_file))
        sources.append({"layer": "repo_file", "path": str(repo_file)})

    # Deterministic fallback for zero-config legacy Java repos (avoids profile_doc=null Catch-22).
    if meta["stack"] == "default" and "profile_doc" not in explicit_fields:
        if any((repo_dir / marker).is_file() for marker in JAVA_BUILD_MARKERS):
            meta["stack"] = "java-microservice"
            if (PROFILES_DIR / "java-microservice.md").is_file():
                meta["profile_doc"] = "java-microservice.md"
            if "test_paths" not in explicit_fields:
                meta["test_paths"] = ["src/test/**"]

    # Prevent cross-stack leakage: non-Java stacks only inherit stack-agnostic global adapters
    # unless inherit_global_adapters=true is explicitly set.
    inherit_all = (
        meta["inherit_global_adapters"]
        if meta["inherit_global_adapters"] is not None
        else meta["stack"] in ("default", "java-microservice")
    )
    raw_adapters = (
        dict(global_adapters)
        if inherit_all
        else {k: v for k, v in global_adapters.items() if k in CROSS_STACK_GLOBAL_ADAPTERS}
    )
    raw_adapters.update(repo_adapters)

    adapters, disabled, human_gate_caps = _normalize_adapters(raw_adapters)
    out_meta = {k: v for k, v in meta.items() if k != "inherit_global_adapters"}
    return {
        "repo": str(repo_dir), "repo_name": eff_name, **out_meta, "adapters": adapters,
        "disabled_capabilities": disabled, "human_gate_capabilities": human_gate_caps, "sources": sources,
    }


def _format_human(res: dict[str, Any]) -> str:
    srcs = ",".join(
        f"{s['layer']}:{s['path']}" + (f"#{s['repo_name']}" if "repo_name" in s else "") for s in res["sources"]
    )
    fields = ("repo", "repo_name", "stack", "profile_doc", "worktree_strategy", "delivery_exit", "build_check")
    lists = ("test_paths", "human_gates", "disabled_capabilities", "human_gate_capabilities")
    lines = [f"{k}={res[k] or ''}" for k in fields] + [f"{k}={','.join(res[k])}" for k in lists]
    lines += [f"sources={srcs}", f"json={json.dumps(res, ensure_ascii=False, separators=(',', ':'))}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve 3-tier /flow repo capabilities (read-only)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("resolve", help="Resolve effective repo profile and adapters")
    p.add_argument("--repo", default=".", help="Target repository path (default: cwd)")
    p.add_argument("--repo-name", default=None, help="Explicit repo_profiles lookup key")
    p.add_argument("--config", default=None, help="Explicit feishu.json config path")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit compact JSON only")
    args = parser.parse_args(argv)
    try:
        res = resolve_profile(repo=args.repo, repo_name=args.repo_name, config_path=args.config)
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, separators=(",", ":")) if args.as_json else _format_human(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
