#!/usr/bin/env python3
"""Stateless lark-cli wrapper for /flow Base ledger & Wiki child operations.

Encapsulates protocol pitfalls ONLY — contains zero workflow routing logic:
- Resolves ${FLOW_CONFIG} -> ~/.config/agent-flow/feishu.json -> ~/.config/agent-req/feishu.json.
- Always uses --as user and --json (never leaks .ndjson files into cwd).
- Strips Markdown auto-link wrappers ([url](url)) on URL/impl_ref readback.
- Wraps status SingleSelect as ["VALUE"] and enforces write-once 提测日期.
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
    cfg = _load_config()
    rec = _get_record(cfg, args.deliverable_id)
    if rec is None:
        raise RuntimeError(f"Record not found: {args.deliverable_id}")

    fields: dict[str, Any] = {}
    if args.status is not None:
        fields["status"] = [args.status]
    if args.impl_ref is not None:
        fields["impl_ref"] = _strip_md_link(args.impl_ref)
    if args.targets is not None:
        fields["targets"] = args.targets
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
            exec_items = []
        if args.blocker_exec is not None:
            exec_items = [args.blocker_exec.strip()] if args.blocker_exec.strip() else []
        if args.clear_release_blocker:
            rel_items = []
        if args.add_release_blocker is not None:
            msg = args.add_release_blocker.strip()
            if msg:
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
    p_patch.add_argument("--targets", default=None)
    p_patch.add_argument("--set-test-date", default=None, help="Write-once 提测日期 (YYYY-MM-DD)")
    p_patch.add_argument("--set-release-date", default=None, help="上线日期 (YYYY-MM-DD)")
    p_patch.add_argument("--blocker-exec", default=None, help="Set execution blocker line")
    p_patch.add_argument("--clear-exec-blocker", action="store_true", help="Clear execution blockers only (preserves [上线阻塞])")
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
