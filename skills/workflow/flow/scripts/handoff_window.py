#!/usr/bin/env python3
"""Open or reuse a dedicated Antigravity delivery window (flow-<title>).

Uses the local ConversationService HTTP+JSON API with zero prompt bloat:
- Idempotently checks existing conversations tagged ["flow-deliver", deliverable_id].
- Inherits ANTIGRAVITY_PROJECT_ID when present.
- Pins model explicitly (never silently falls back to server default "flash").
- Exits 3 when Antigravity API env vars are unavailable so callers fall back cleanly.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


def _call(addr: str, token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
            "Connection": "close",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _build_title(deliverable_id: str, raw_title: str | None) -> str:
    base = (raw_title or deliverable_id).strip()
    if base.startswith("flow-"):
        return base
    if base.startswith("orch-"):
        base = base[5:].lstrip("- ")
    if base.endswith("-orch"):
        base = base[:-5].rstrip("- ")
    return f"flow-{base}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Open or reuse an Antigravity delivery window named flow-<title>"
    )
    parser.add_argument("deliverable_id", help="Stable deliverable ID")
    parser.add_argument("--title", default=None, help="Display name (prefix flow- added automatically)")
    parser.add_argument(
        "--model",
        default=os.environ.get("FLOW_HANDOFF_MODEL") or "gemini-4-neon-high",
        help="Model ID for the new window (default: $FLOW_HANDOFF_MODEL or gemini-4-neon-high)",
    )
    parser.add_argument("--prompt", default=None, help="Initial prompt (default: '/flow deliver <deliverable_id>')")
    parser.add_argument("--allow-duplicate", action="store_true", help="Create even if a tagged window exists")
    parser.add_argument("--dry-run", action="store_true", help="Print payload without calling CreateConversation")
    args = parser.parse_args()

    title = _build_title(args.deliverable_id, args.title)
    prompt_text = args.prompt or f"/flow deliver {args.deliverable_id}"
    tags = ["flow-deliver", args.deliverable_id]
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    create_payload: dict[str, Any] = {
        "title": title,
        "model": args.model,
        "tags": tags,
        "prompt": [{"text": prompt_text}],
    }
    if project_id:
        create_payload["projectId"] = project_id

    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "payload": create_payload}, ensure_ascii=False))
        return 0

    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        print(json.dumps({
            "ok": False,
            "reason": "env_missing",
            "fallback": prompt_text,
        }, ensure_ascii=False))
        return 3

    try:
        if not args.allow_duplicate:
            # Query recent conversations in small pages without server-side `tags` filter
            # (large pageSize / server-side tag filtering can stall on large histories).
            want_tags = set(tags)
            match = None
            page_token = ""
            for _ in range(4):
                list_payload: dict[str, Any] = {
                    "pageSize": 5,
                    "includeArchived": False,
                }
                if project_id:
                    list_payload["projectId"] = project_id
                if page_token:
                    list_payload["pageToken"] = page_token
                listed = _call(addr, token, "ListConversations", list_payload)
                for conv in listed.get("conversations") or []:
                    meta_tags = set((conv.get("metadata") or {}).get("tags") or [])
                    ann_tags = set((conv.get("annotations") or {}).get("tags") or [])
                    ann_title = (conv.get("annotations") or {}).get("title") or ""
                    if want_tags.issubset(meta_tags | ann_tags) or ann_title == title:
                        match = conv
                        break
                if match is not None:
                    break
                page_token = listed.get("nextPageToken") or ""
                if not page_token:
                    break
            if match is not None:
                ann_title = (match.get("annotations") or {}).get("title") or title
                print(json.dumps({
                    "ok": True,
                    "created": False,
                    "conversation_id": match.get("id"),
                    "title": ann_title,
                    "run_state": (match.get("state") or {}).get("runState"),
                }, ensure_ascii=False))
                return 0

        created = _call(addr, token, "CreateConversation", create_payload)
        conv = created.get("conversation") or {}
        print(json.dumps({
            "ok": True,
            "created": True,
            "conversation_id": conv.get("id"),
            "title": (conv.get("annotations") or {}).get("title") or title,
            "model": args.model,
        }, ensure_ascii=False))
        return 0
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        print(json.dumps({
            "ok": False,
            "reason": f"http_{exc.code}",
            "detail": body,
            "fallback": prompt_text,
        }, ensure_ascii=False))
        return 1
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "reason": type(exc).__name__,
            "detail": str(exc)[:300],
            "fallback": prompt_text,
        }, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
