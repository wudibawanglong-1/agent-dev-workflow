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
import contextlib
import fcntl
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

DEFAULT_PAGE_SIZE = int(os.environ.get("FLOW_HANDOFF_PAGE_SIZE", "20"))
DEFAULT_MAX_PAGES = int(os.environ.get("FLOW_HANDOFF_MAX_PAGES", "50"))
DEFAULT_LOCK_TIMEOUT_SEC = float(os.environ.get("FLOW_HANDOFF_LOCK_TIMEOUT_SEC", "30"))


class PaginationIncompleteError(RuntimeError):
    """Raised when ListConversations cannot be exhausted before deciding whether to create."""


class AmbiguousProjectIdentityError(RuntimeError):
    """Raised when a matching deliverable tag has missing/ambiguous project identity."""


@contextlib.contextmanager
def _handoff_lock(project_id: str, deliverable_id: str, timeout_sec: float | None = None) -> Iterator[None]:
    """Serialize lookup-then-create per (project_id, deliverable_id) via local flock."""
    lock_dir = Path(os.environ.get("FLOW_HANDOFF_LOCK_DIR", "/tmp/flow-handoff-locks")).expanduser()
    lock_dir.mkdir(parents=True, exist_ok=True)
    key = f"{project_id}\x00{deliverable_id}".encode("utf-8")
    digest = hashlib.sha256(key).hexdigest()[:24]
    lock_path = lock_dir / f"handoff-{digest}.lock"
    wait_limit = DEFAULT_LOCK_TIMEOUT_SEC if timeout_sec is None else float(timeout_sec)
    deadline = time.monotonic() + max(0.0, wait_limit)
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting {wait_limit:.1f}s for handoff lock: {deliverable_id}"
                    )
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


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


def _extract_project_id(conv: dict[str, Any]) -> str:
    meta = conv.get("metadata") or {}
    ann = conv.get("annotations") or {}
    return str(conv.get("projectId") or meta.get("projectId") or ann.get("projectId") or "").strip()


def _conversation_matches_identity(
    conv: dict[str, Any],
    *,
    want_tags: set[str],
    project_id: str,
) -> bool:
    """Match strictly by verified non-empty projectId + deliverable_id tags; never reuse by title."""
    if not project_id:
        return False
    meta = conv.get("metadata") or {}
    ann = conv.get("annotations") or {}
    conv_tags = set(meta.get("tags") or []) | set(ann.get("tags") or [])
    if not want_tags.issubset(conv_tags):
        return False
    conv_proj = _extract_project_id(conv)
    if not conv_proj:
        raise AmbiguousProjectIdentityError(
            f"Conversation {conv.get('id')!r} matches tags {sorted(want_tags)} but lacks projectId; "
            f"refusing ambiguous automatic reuse or duplicate creation"
        )
    return conv_proj == project_id


def _find_existing_conversation(
    addr: str,
    token: str,
    *,
    want_tags: set[str],
    project_id: str,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> dict[str, Any] | None:
    if not project_id:
        raise AmbiguousProjectIdentityError(
            "Non-empty ANTIGRAVITY_PROJECT_ID is required to match existing delivery windows"
        )
    page_token = ""
    seen_tokens: set[str] = set()
    pages = max(1, int(max_pages))
    size = max(1, int(page_size))

    for _ in range(pages):
        list_payload: dict[str, Any] = {
            "pageSize": size,
            "includeArchived": False,
            "projectId": project_id,
        }
        if page_token:
            list_payload["pageToken"] = page_token
        listed = _call(addr, token, "ListConversations", list_payload)
        for conv in listed.get("conversations") or []:
            if _conversation_matches_identity(conv, want_tags=want_tags, project_id=project_id):
                return conv
        next_token = str(listed.get("nextPageToken") or "").strip()
        if not next_token:
            return None
        if next_token in seen_tokens:
            raise PaginationIncompleteError(
                f"ListConversations returned repeated pageToken {next_token!r}; refusing to create duplicate window"
            )
        seen_tokens.add(next_token)
        page_token = next_token

    raise PaginationIncompleteError(
        f"ListConversations exceeded max_pages={pages} without exhausting pages; refusing to create duplicate window"
    )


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
    if not project_id:
        print(json.dumps({
            "ok": False,
            "reason": "project_id_missing",
            "detail": "ANTIGRAVITY_PROJECT_ID is required to uniquely scope delivery windows",
            "fallback": prompt_text,
        }, ensure_ascii=False))
        return 3

    try:
        with _handoff_lock(project_id, args.deliverable_id):
            if not args.allow_duplicate:
                page_size = int(os.environ.get("FLOW_HANDOFF_PAGE_SIZE", str(DEFAULT_PAGE_SIZE)))
                max_pages = int(os.environ.get("FLOW_HANDOFF_MAX_PAGES", str(DEFAULT_MAX_PAGES)))
                match = _find_existing_conversation(
                    addr,
                    token,
                    want_tags=set(tags),
                    project_id=project_id,
                    page_size=page_size,
                    max_pages=max_pages,
                )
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
    except AmbiguousProjectIdentityError as exc:
        print(json.dumps({
            "ok": False,
            "reason": "ambiguous_project_identity",
            "detail": str(exc)[:300],
            "fallback": prompt_text,
        }, ensure_ascii=False))
        return 1
    except PaginationIncompleteError as exc:
        print(json.dumps({
            "ok": False,
            "reason": "pagination_incomplete",
            "detail": str(exc)[:300],
            "fallback": prompt_text,
        }, ensure_ascii=False))
        return 1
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
