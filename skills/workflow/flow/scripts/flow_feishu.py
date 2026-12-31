#!/usr/bin/env python3
"""Stateless lark-cli wrapper for /flow Base ledger & Wiki child operations.

Encapsulates protocol pitfalls ONLY — contains zero workflow routing logic:
- Resolves ${FLOW_CONFIG} -> ~/.config/agent-flow/feishu.json -> ~/.config/agent-req/feishu.json.
- Always uses --as user and --json (never leaks .ndjson files into cwd).
- Strips Markdown auto-link wrappers ([url](url)) on URL/impl_ref readback.
  - Wraps status SingleSelect as ["VALUE"] and enforces write-once 提测日期.
- Supports per-repo partial merge on `targets` (`--repo` + `--branch/--feature-sha/--verified-sha/--deploy-sha`) and repo-scoped `blocker` updates so multi-repo deliverables sharing one row never clobber sibling repos.
- Preserves [上线阻塞] lines when clearing execution blockers.
- Never passes --space-id to `lark-cli wiki +move`.
- Retries transient Feishu error 1254291 once serially.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)]+)\)")
WIKI_TOKEN_RE = re.compile(r"/wiki/([A-Za-z0-9_-]+)")
TARGET_LINE_RE = re.compile(r"^([A-Za-z0-9._/-]+)(?:@([^\s(]+))?(?:\s*\(([^)]*)\))?$")
RELEASE_TAG = "[上线阻塞]"


def _load_config() -> dict[str, Any]:
    env_cfg = os.environ.get("FLOW_CONFIG", "").strip()
    candidates = [Path(env_cfg).expanduser()] if env_cfg else [
        Path.home() / ".config/agent-flow/feishu.json",
        Path.home() / ".config/agent-req/feishu.json",
    ]
    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise RuntimeError(f"Flow config not found in: {[str(p) for p in candidates]}")


def _run_lark(args: list[str], retry_1254291: bool = True) -> dict[str, Any]:
    cmd = ["lark-cli", *args, "--as", "user"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    raw = proc.stdout.strip()
    if not raw:
        raise RuntimeError(f"lark-cli failed (rc={proc.returncode}): {proc.stderr.strip()[:400]}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from lark-cli: {raw[:300]}") from exc
    if not data.get("ok"):
        err_blob = json.dumps(data, ensure_ascii=False)
        if retry_1254291 and "1254291" in err_blob:
            time.sleep(0.8)
            return _run_lark(args, retry_1254291=False)
        raise RuntimeError(f"lark-cli error: {err_blob[:400]}")
    return data


def _strip_md_link(val: Any) -> str | None:
    if val is None:
        return None
    text = str(val).strip()
    if not text:
        return None
    return MD_LINK_RE.sub(r"\1", text)


def _extract_wiki_token(url_or_token: str) -> str:
    raw = (_strip_md_link(url_or_token) or "").strip()
    m = WIKI_TOKEN_RE.search(raw)
    if m:
        return m.group(1)
    if "/" not in raw and raw:
        return raw
    raise ValueError(f"Cannot extract wiki node_token from: {url_or_token}")


def _row_to_dict(data: dict[str, Any], index: int = 0) -> dict[str, Any]:
    fields = data.get("fields") or []
    rows = data.get("data") or []
    ids = data.get("record_id_list") or []
    row = rows[index]
    out: dict[str, Any] = {"record_id": ids[index] if index < len(ids) else None}
    for k, v in zip(fields, row):
        if k == "status" and isinstance(v, list):
            out[k] = v[0] if v else None
        elif k in ("workspace_url", "impl_ref"):
            out[k] = _strip_md_link(v)
        else:
            out[k] = v
    return out


def _get_record(cfg: dict[str, Any], deliverable_id: str) -> dict[str, Any] | None:
    flt = json.dumps(
        {"logic": "and", "conditions": [["deliverable_id", "==", deliverable_id]]},
        ensure_ascii=False,
    )
    res = _run_lark([
        "base", "+record-list",
        "--base-token", cfg["base_token"],
        "--table-id", cfg["table_id"],
        "--filter-json", flt,
        "--json",
    ])
    rows = (res.get("data") or {}).get("data") or []
    if not rows:
        return None
    if len(rows) > 1:
        raise RuntimeError(f"Duplicate Base rows found for deliverable_id={deliverable_id} (count={len(rows)})")
    return _row_to_dict(res["data"], 0)


def _list_children(space_id: str, parent_token: str | None) -> list[dict[str, Any]]:
    args = ["wiki", "+node-list", "--space-id", space_id, "--page-all", "--json"]
    if parent_token:
        args += ["--parent-node-token", parent_token]
    res = _run_lark(args)
    data = res.get("data") or {}
    if isinstance(data, list):
        return data
    for key in ("items", "nodes", "children"):
        if isinstance(data.get(key), list):
            return data[key]
    return []


def _find_or_create_child(
    space_id: str,
    parent_token: str | None,
    title: str,
    ensure: bool,
) -> dict[str, Any]:
    items = _list_children(space_id, parent_token)
    matches = [it for it in items if (it.get("title") or "").strip() == title.strip()]
    if len(matches) > 1:
        raise RuntimeError(f"Ambiguous duplicate wiki nodes titled {title!r} under {parent_token or 'root'}")
    if matches:
        node = matches[0]
        return {
            "found": True,
            "created": False,
            "node_token": node.get("node_token"),
            "title": node.get("title"),
            "url": node.get("url") or f"https://feishu.cn/wiki/{node.get('node_token')}",
        }
    if not ensure:
        return {"found": False, "created": False, "node_token": None, "title": title, "url": None}
    args = ["wiki", "+node-create", "--title", title]
    if parent_token:
        args += ["--parent-node-token", parent_token]
    else:
        args += ["--space-id", space_id]
    res = _run_lark(args)
    node = (res.get("data") or {}).get("node") or (res.get("data") or {})
    tok = node.get("node_token")
    return {
        "found": True,
        "created": True,
        "node_token": tok,
        "title": node.get("title") or title,
        "url": node.get("url") or (f"https://feishu.cn/wiki/{tok}" if tok else None),
    }


def _split_blockers(raw: str | None) -> tuple[list[str], list[str]]:
    if not raw:
        return [], []
    exec_items: list[str] = []
    rel_items: list[str] = []
    for line in str(raw).splitlines():
        s = line.strip()
        if not s:
            continue
        if RELEASE_TAG in s:
            rel_items.append(s)
        else:
            exec_items.append(s)
    return exec_items, rel_items


def _has_repo_tag(line: str, repo: str) -> bool:
    tag = f"[{repo}]"
    return line.startswith(tag) or f"{RELEASE_TAG}{tag}" in line or f"{RELEASE_TAG} {tag}" in line


def _split_target_segments(raw: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in raw:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif (ch == "\n" or (ch == ";" and depth == 0)):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _parse_targets(raw: str | None) -> list[dict[str, Any]]:
    if not raw or not str(raw).strip():
        return []
    entries: list[dict[str, Any]] = []
    for seg in _split_target_segments(str(raw)):
        m = TARGET_LINE_RE.match(seg)
        if not m:
            entries.append({"raw": seg})
            continue
        repo, branch, kv_blob = m.group(1), m.group(2) or "-", m.group(3) or ""
        kv: dict[str, str] = {}
        extra: list[str] = []
        if kv_blob.strip():
            for part in kv_blob.split(","):
                item = part.strip()
                if not item:
                    continue
                if "=" in item:
                    k, v = item.split("=", 1)
                    kv[k.strip()] = v.strip() or "-"
                else:
                    extra.append(item)
        entries.append({
            "repo": repo,
            "branch": branch,
            "feature": kv.get("feature", "-"),
            "verified": kv.get("verified", "-"),
            "deploy": kv.get("deploy", "-"),
            "extra_kv": {k: v for k, v in kv.items() if k not in ("feature", "verified", "deploy")},
            "extra_raw": extra,
        })
    return entries


def _upsert_target_entry(
    entries: list[dict[str, Any]],
    repo: str,
    branch: str | None = None,
    feature_sha: str | None = None,
    verified_sha: str | None = None,
    deploy_sha: str | None = None,
) -> list[dict[str, Any]]:
    def _clean(val: str | None, cur: str) -> str:
        if val is None:
            return cur
        s = val.strip()
        return s if s else "-"

    for entry in entries:
        if entry.get("repo") == repo:
            entry["branch"] = _clean(branch, entry.get("branch", "-"))
            entry["feature"] = _clean(feature_sha, entry.get("feature", "-"))
            entry["verified"] = _clean(verified_sha, entry.get("verified", "-"))
            entry["deploy"] = _clean(deploy_sha, entry.get("deploy", "-"))
            return entries

    entries.append({
        "repo": repo,
        "branch": _clean(branch, "-"),
        "feature": _clean(feature_sha, "-"),
        "verified": _clean(verified_sha, "-"),
        "deploy": _clean(deploy_sha, "-"),
        "extra_kv": {},
        "extra_raw": [],
    })
    return entries


def _format_targets(entries: list[dict[str, Any]]) -> str | None:
    lines: list[str] = []
    for entry in entries:
        if "raw" in entry:
            lines.append(entry["raw"])
            continue
        repo = entry["repo"]
        branch = entry.get("branch", "-")
        head = f"{repo}@{branch}" if branch and branch != "-" else repo
        parts = [
            f"feature={entry.get('feature', '-')}",
            f"verified={entry.get('verified', '-')}",
            f"deploy={entry.get('deploy', '-')}",
        ]
        for k, v in (entry.get("extra_kv") or {}).items():
            parts.append(f"{k}={v}")
        parts.extend(entry.get("extra_raw") or [])
        lines.append(f"{head} ({', '.join(parts)})")
    return "\n".join(lines) if lines else None


def _normalize_date(val: str) -> str:
    s = val.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return f"{s} 00:00"
    return s


def cmd_get(args: argparse.Namespace) -> int:
    cfg = _load_config()
    rec = _get_record(cfg, args.deliverable_id)
    if rec is None:
        print(json.dumps({"ok": True, "found": False, "record": None}, ensure_ascii=False))
        return 0
    print(json.dumps({"ok": True, "found": True, "record": rec}, ensure_ascii=False))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    cfg = _load_config()
    rec = _get_record(cfg, args.deliverable_id)
    if rec is not None:
        print(json.dumps({"ok": True, "created": False, "record": rec}, ensure_ascii=False))
        return 0

    node_title = f"{args.deliverable_id} {args.title}".strip()
    node = _find_or_create_child(
        cfg["space_id"], cfg["active_folder_node_token"], node_title, ensure=True
    )
    raw_url = _strip_md_link(node.get("url"))
    if not raw_url:
        raise RuntimeError("Created wiki node has no URL")
    # Preserve tenant domain from active_folder_url when node-create omits full host.
    if raw_url.startswith("https://feishu.cn/wiki/") and cfg.get("active_folder_url", "").startswith("https://"):
        host = cfg["active_folder_url"].split("/wiki/", 1)[0]
        raw_url = f"{host}/wiki/{node['node_token']}"

    payload = json.dumps({
        "create_records": [{
            "deliverable_id": args.deliverable_id,
            "req_id": args.req_id,
            "title": args.title,
            "status": ["DESIGN"],
            "workspace_url": raw_url,
        }]
    }, ensure_ascii=False)
    _run_lark([
        "base", "+record-batch-create",
        "--base-token", cfg["base_token"],
        "--table-id", cfg["table_id"],
        "--json", payload,
    ])
    created = _get_record(cfg, args.deliverable_id)
    print(json.dumps({"ok": True, "created": True, "record": created}, ensure_ascii=False))
    return 0


def cmd_patch(args: argparse.Namespace) -> int:
    partial_target_used = any(
        v is not None for v in (args.branch, args.feature_sha, args.verified_sha, args.deploy_sha)
    )
    if partial_target_used and not args.repo:
        raise ValueError("--branch/--feature-sha/--verified-sha/--deploy-sha require --repo <repo>")
    if partial_target_used and args.targets is not None:
        raise ValueError("Cannot combine full --targets overwrite with partial --repo target flags")

    cfg = _load_config()
    rec = _get_record(cfg, args.deliverable_id)
    if rec is None:
        raise RuntimeError(f"Record not found: {args.deliverable_id}")

    repo_scope = args.repo.strip() if args.repo and args.repo.strip() else None

    fields: dict[str, Any] = {}
    if args.status is not None:
        fields["status"] = [args.status]
    if args.impl_ref is not None:
        fields["impl_ref"] = _strip_md_link(args.impl_ref)
    if args.targets is not None:
        fields["targets"] = args.targets
    elif partial_target_used and repo_scope:
        entries = _parse_targets(rec.get("targets"))
        _upsert_target_entry(
            entries,
            repo=repo_scope,
            branch=args.branch,
            feature_sha=args.feature_sha,
            verified_sha=args.verified_sha,
            deploy_sha=args.deploy_sha,
        )
        fields["targets"] = _format_targets(entries)
    if args.set_test_date is not None and not rec.get("提测日期"):
        fields["提测日期"] = _normalize_date(args.set_test_date)
    if args.set_release_date is not None:
        fields["上线日期"] = _normalize_date(args.set_release_date)

    blocker_touched = any([
        args.clear_exec_blocker,
        args.clear_release_blocker,
        args.blocker_exec is not None,
        args.add_release_blocker is not None,
    ])
    if blocker_touched:
        exec_items, rel_items = _split_blockers(rec.get("blocker"))
        if args.clear_exec_blocker:
            if repo_scope:
                exec_items = [it for it in exec_items if not _has_repo_tag(it, repo_scope)]
            else:
                exec_items = []
        if args.blocker_exec is not None:
            msg = args.blocker_exec.strip()
            if repo_scope:
                exec_items = [it for it in exec_items if not _has_repo_tag(it, repo_scope)]
                if msg:
                    tagged_exec = msg if msg.startswith(f"[{repo_scope}]") else f"[{repo_scope}] {msg}"
                    exec_items.append(tagged_exec)
            else:
                exec_items = [msg] if msg else []
        if args.clear_release_blocker:
            if repo_scope:
                rel_items = [it for it in rel_items if not _has_repo_tag(it, repo_scope)]
            else:
                rel_items = []
        if args.add_release_blocker is not None:
            msg = args.add_release_blocker.strip()
            if msg:
                if repo_scope and f"[{repo_scope}]" not in msg:
                    body = msg[len(RELEASE_TAG):].strip() if msg.startswith(RELEASE_TAG) else msg
                    tagged = f"{RELEASE_TAG}[{repo_scope}] {body}"
                else:
                    tagged = msg if RELEASE_TAG in msg else f"{RELEASE_TAG} {msg}"
                if tagged not in rel_items:
                    rel_items.append(tagged)
        merged = exec_items + rel_items
        fields["blocker"] = "\n".join(merged) if merged else None

    if not fields:
        print(json.dumps({"ok": True, "updated": False, "record": rec}, ensure_ascii=False))
        return 0

    payload = json.dumps({"update_records": {rec["record_id"]: fields}}, ensure_ascii=False)
    _run_lark([
        "base", "+record-batch-update",
        "--base-token", cfg["base_token"],
        "--table-id", cfg["table_id"],
        "--json", payload,
    ])
    updated = _get_record(cfg, args.deliverable_id)
    print(json.dumps({"ok": True, "updated": True, "patched_fields": sorted(fields.keys()), "record": updated}, ensure_ascii=False))
    return 0


def cmd_find_child(args: argparse.Namespace) -> int:
    cfg = _load_config()
    parent_token = _extract_wiki_token(args.parent)
    result = _find_or_create_child(cfg["space_id"], parent_token, args.title, ensure=args.ensure)
    if (result.get("url") or "").startswith("https://feishu.cn/wiki/") and cfg.get("active_folder_url", "").startswith("https://"):
        host = cfg["active_folder_url"].split("/wiki/", 1)[0]
        result["url"] = f"{host}/wiki/{result['node_token']}"
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    cfg = _load_config()
    rec = _get_record(cfg, args.deliverable_id)
    if rec is None or not rec.get("workspace_url"):
        raise RuntimeError(f"Record or workspace_url missing for: {args.deliverable_id}")
    src_token = _extract_wiki_token(rec["workspace_url"])
    month_fmt = cfg.get("archive_month_format") or "%Y%m"
    month = args.month or dt.datetime.now().strftime(month_fmt)
    dst_node = _find_or_create_child(cfg["space_id"], None, month, ensure=True)
    dst_token = dst_node["node_token"]
    # Never pass --space-id to wiki +move.
    _run_lark([
        "wiki", "+move",
        "--node-token", src_token,
        "--target-parent-token", dst_token,
        "--format", "json",
    ])
    print(json.dumps({
        "ok": True,
        "moved": True,
        "deliverable_id": args.deliverable_id,
        "src_node_token": src_token,
        "target_month": month,
        "target_parent_token": dst_token,
    }, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Stateless Feishu Base/Wiki helper for /flow")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_get = sub.add_parser("get", help="Fetch single Base row by deliverable_id")
    p_get.add_argument("deliverable_id")
    p_get.set_defaults(func=cmd_get)

    p_init = sub.add_parser("init", help="Idempotently create Wiki workspace node and DESIGN Base row")
    p_init.add_argument("deliverable_id")
    p_init.add_argument("--req-id", required=True)
    p_init.add_argument("--title", required=True)
    p_init.set_defaults(func=cmd_init)

    p_patch = sub.add_parser("patch", help="Safely patch specified Base row fields")
    p_patch.add_argument("deliverable_id")
    p_patch.add_argument("--status", default=None)
    p_patch.add_argument("--impl-ref", default=None)
    p_patch.add_argument("--targets", default=None, help="Overwrite full targets string (legacy/single-repo)")
    p_patch.add_argument("--repo", default=None, help="Scope partial target merge and blocker updates to <repo>")
    p_patch.add_argument("--branch", default=None, help="Partial target branch for --repo")
    p_patch.add_argument("--feature-sha", default=None, help="Partial feature SHA for --repo ('' or '-' to reset)")
    p_patch.add_argument("--verified-sha", default=None, help="Partial verified_code_sha for --repo")
    p_patch.add_argument("--deploy-sha", default=None, help="Partial deploy_sha for --repo")
    p_patch.add_argument("--set-test-date", default=None, help="Write-once 提测日期 (YYYY-MM-DD)")
    p_patch.add_argument("--set-release-date", default=None, help="上线日期 (YYYY-MM-DD)")
    p_patch.add_argument("--blocker-exec", default=None, help="Set execution blocker line (scoped to --repo when set)")
    p_patch.add_argument("--clear-exec-blocker", action="store_true", help="Clear execution blockers (scoped to --repo when set; preserves [上线阻塞])")
    p_patch.add_argument("--add-release-blocker", default=None, help="Append persistent [上线阻塞] line")
    p_patch.add_argument("--clear-release-blocker", action="store_true", help="Clear [上线阻塞] lines once verified resolved")
    p_patch.set_defaults(func=cmd_patch)

    p_fc = sub.add_parser("find-child", help="Find (or with --ensure create) exact-title child wiki node")
    p_fc.add_argument("parent", help="Parent wiki URL or node_token")
    p_fc.add_argument("title", help="Exact child node title")
    p_fc.add_argument("--ensure", action="store_true")
    p_fc.set_defaults(func=cmd_find_child)

    p_arch = sub.add_parser("archive", help="Move deliverable wiki node into YYYYMM archive folder")
    p_arch.add_argument("deliverable_id")
    p_arch.add_argument("--month", default=None)
    p_arch.set_defaults(func=cmd_archive)

    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
