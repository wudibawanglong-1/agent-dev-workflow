#!/usr/bin/env python3
"""Stateless lark-cli wrapper for /flow Base ledger & Wiki child operations.

Encapsulates protocol pitfalls ONLY — contains zero workflow routing logic:
- Resolves ${FLOW_CONFIG} -> ~/.config/agent-flow/feishu.json -> ~/.config/agent-req/feishu.json.
- Always uses --as user and --json (never leaks .ndjson files into cwd).
- Strips Markdown auto-link wrappers ([url](url)) on URL/impl_ref readback.
- Wraps status SingleSelect as ["VALUE"] and enforces write-once 提测日期.
- Supports per-repo partial merge on `targets` (`--repo` + `--branch/--feature-sha/--verified-sha/--deploy-sha`) and strict prefix-scoped `blocker` updates (auto-cleaning legacy unscoped execution blockers on single-repo rows).
- Provides 0-Token multi-deliverable reconciliation (`status [--check-rev] [--json]`) comparing Base ledger 3-SHAs against local Git branches and optional Feishu doc `revision_id`.
- Preserves [上线阻塞] lines when clearing execution blockers.
- Never passes --space-id to `lark-cli wiki +move`.
- Retries transient Feishu error 1254291 once serially.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)]+)\)")
WIKI_TOKEN_RE = re.compile(r"/wiki/([A-Za-z0-9_-]+)")
TARGET_LINE_RE = re.compile(r"^([A-Za-z0-9._/-]+)(?:@([^\s(]+))?(?:\s*\(([^)]*)\))?$")
REPO_TAG_HEAD_RE = re.compile(r"^\[([A-Za-z0-9._/-]+)\](?:\s+|$)")
IMPL_REV_RE = re.compile(r"(https?://[^\s,;]+)\s*@rev:([A-Za-z0-9_-]+)")
RELEASE_TAG = "[上线阻塞]"
EXEC_TYPE_PREFIXES = ("[BLOCKED]", "[FUSE]", "[决策熔断", "[执行阻塞")
TERMINAL_STATUSES = frozenset({"CLOSED", "CANCELLED", "RELEASED"})
DEFAULT_LARK_TIMEOUT_SEC = float(os.environ.get("FLOW_LARK_TIMEOUT_SEC", "25"))
DEFAULT_LOCK_TIMEOUT_SEC = float(os.environ.get("FLOW_LOCK_TIMEOUT_SEC", "30"))
PATCH_MAX_ATTEMPTS = 3

_ACTIVE_LARK_TIMEOUT: float | None = None
_ACTIVE_LARK_DEADLINE: float | None = None


class LarkTimeoutError(TimeoutError):
    """Raised when a lark-cli invocation or overall operation budget times out."""


class PartialWriteError(RuntimeError):
    """Raised when a multi-step document mutation leaves partial state; must not fall back silently."""


class PrdFallbackAllowedError(RuntimeError):
    """Raised strictly for pre-mutation read-only/permission/layout refusals safe to route to fallback_doc."""


READONLY_PERMISSION_MARKERS = (
    "permission",
    "forbidden",
    "no permission",
    "readonly",
    "read-only",
    "access denied",
    "unauthorized",
    "99991672",
    "1770032",
    "1770003",
)
HTTP_403_RE = re.compile(r"\b(?:http\s*403|status(?:\s*code)?\s*[:=]?\s*403|code\s*[:=]?\s*403)\b", re.I)


def _is_readonly_permission_error(exc: Exception) -> bool:
    msg = str(exc)
    msg_l = msg.lower()
    return any(marker in msg_l for marker in READONLY_PERMISSION_MARKERS) or bool(HTTP_403_RE.search(msg))


def _sleep_bounded(seconds: float) -> None:
    """Sleep up to `seconds`, honoring any active overall operation deadline."""
    if seconds <= 0:
        return
    if _ACTIVE_LARK_DEADLINE is not None:
        remaining = _ACTIVE_LARK_DEADLINE - time.monotonic()
        if remaining <= 0:
            raise LarkTimeoutError("lark-cli operation deadline exceeded")
        if remaining <= seconds:
            time.sleep(remaining)
            raise LarkTimeoutError("lark-cli operation deadline exceeded")
    time.sleep(seconds)


@contextlib.contextmanager
def lark_timeout_budget(
    call_timeout: float | None = None,
    total_deadline_sec: float | None = None,
) -> Iterator[None]:
    """Scope per-call timeout and total wall-clock deadline for nested _run_lark calls."""
    global _ACTIVE_LARK_TIMEOUT, _ACTIVE_LARK_DEADLINE
    prev_timeout = _ACTIVE_LARK_TIMEOUT
    prev_deadline = _ACTIVE_LARK_DEADLINE
    if call_timeout is not None:
        _ACTIVE_LARK_TIMEOUT = float(call_timeout)
    if total_deadline_sec is not None:
        new_deadline = time.monotonic() + float(total_deadline_sec)
        _ACTIVE_LARK_DEADLINE = (
            min(prev_deadline, new_deadline) if prev_deadline is not None else new_deadline
        )
    try:
        yield
    finally:
        _ACTIVE_LARK_TIMEOUT = prev_timeout
        _ACTIVE_LARK_DEADLINE = prev_deadline


def _effective_lark_timeout(explicit_timeout: float | None = None) -> float:
    base = (
        float(explicit_timeout)
        if explicit_timeout is not None
        else (_ACTIVE_LARK_TIMEOUT if _ACTIVE_LARK_TIMEOUT is not None else DEFAULT_LARK_TIMEOUT_SEC)
    )
    if _ACTIVE_LARK_DEADLINE is not None:
        remaining = _ACTIVE_LARK_DEADLINE - time.monotonic()
        if remaining <= 0:
            raise LarkTimeoutError("lark-cli operation deadline exceeded")
        return max(0.05, min(base, remaining))
    return max(0.05, base)


@contextlib.contextmanager
def _deliverable_lock(deliverable_id: str, timeout_sec: float | None = None) -> Iterator[None]:
    """Serialize read-modify-write Base operations per deliverable_id via local flock."""
    lock_dir = Path(os.environ.get("FLOW_LOCK_DIR", "/tmp/flow-feishu-locks")).expanduser()
    lock_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(deliverable_id.encode("utf-8")).hexdigest()[:24]
    lock_path = lock_dir / f"deliverable-{digest}.lock"
    wait_limit = DEFAULT_LOCK_TIMEOUT_SEC if timeout_sec is None else float(timeout_sec)
    deadline = time.monotonic() + max(0.0, wait_limit)
    bounded_by_lark_deadline = False
    if _ACTIVE_LARK_DEADLINE is not None and _ACTIVE_LARK_DEADLINE < deadline:
        deadline = _ACTIVE_LARK_DEADLINE
        bounded_by_lark_deadline = True
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if bounded_by_lark_deadline:
                        raise LarkTimeoutError(
                            f"Operation deadline exceeded waiting for deliverable lock: {deliverable_id}"
                        )
                    raise TimeoutError(
                        f"Timed out waiting {wait_limit:.1f}s for deliverable lock: {deliverable_id}"
                    )
                time.sleep(min(0.05, remaining))
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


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


def _run_lark(
    args: list[str],
    retry_1254291: bool = True,
    input_text: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    cmd = ["lark-cli", *args, "--as", "user"]
    eff_timeout = _effective_lark_timeout(timeout)
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=eff_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        cmd_tag = " ".join(args[:2])
        raise LarkTimeoutError(
            f"lark-cli timed out after {eff_timeout:.1f}s: {cmd_tag}"
        ) from exc
    raw = proc.stdout.strip()
    if not raw:
        raise RuntimeError(f"lark-cli failed (rc={proc.returncode}): {proc.stderr.strip()[:400]}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from lark-cli (rc={proc.returncode}): {raw[:300]}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected JSON payload from lark-cli (rc={proc.returncode}): {raw[:300]}")
    if not data.get("ok") or proc.returncode != 0:
        err_blob = json.dumps(data, ensure_ascii=False)
        if retry_1254291 and "1254291" in err_blob:
            _sleep_bounded(0.8)
            return _run_lark(args, retry_1254291=False, input_text=input_text, timeout=timeout)
        detail = err_blob if not data.get("ok") else (proc.stderr.strip() or err_blob)
        raise RuntimeError(f"lark-cli error (rc={proc.returncode}): {detail[:400]}")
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
    return (
        line.startswith(tag)
        or line.startswith(f"{RELEASE_TAG}{tag}")
        or line.startswith(f"{RELEASE_TAG} {tag}")
    )


def _extract_exec_repo_tag(line: str) -> str | None:
    for pfx in EXEC_TYPE_PREFIXES:
        if line.startswith(pfx):
            return None
    m = REPO_TAG_HEAD_RE.match(line)
    return m.group(1) if m else None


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


def _fetch_doc_markdown(doc_url_or_token: str) -> str:
    res = _run_lark(["docs", "+fetch", "--doc", doc_url_or_token, "--doc-format", "markdown", "--format", "json"])
    doc = (res.get("data") or {}).get("document") or {}
    return str(doc.get("content") or "")


def _write_workspace_source_index(
    workspace_url: str,
    deliverable_id: str,
    req_id: str,
    prd_url: str | None = None,
    meeting_url: str | None = None,
    source_text: str | None = None,
) -> dict[str, Any]:
    clean_prd = _strip_md_link(prd_url) if prd_url else None
    clean_meeting = _strip_md_link(meeting_url) if meeting_url else None
    clean_text = source_text.strip() if source_text else None
    if not (clean_prd or clean_meeting or clean_text):
        return {"written": False, "reason": "no_source_provided"}

    existing = _fetch_doc_markdown(workspace_url)
    if "## 需求来源" in existing or (clean_prd and clean_prd in existing):
        return {"written": False, "reason": "already_present"}

    lines = [
        "## 需求来源",
        "",
        f"- **交付单元**：`{deliverable_id}`（需求编号：`{req_id}`）",
    ]
    if clean_prd:
        lines.append(f"- **原 PRD**：{clean_prd}")
    if clean_meeting:
        lines.append(f"- **会议纪要 / 逐字稿**：{clean_meeting}")
    if clean_text:
        lines.extend(["", clean_text])
    md_body = "\n".join(lines) + "\n"
    _run_lark(
        ["docs", "+update", "--doc", workspace_url, "--command", "append", "--doc-format", "markdown", "--format", "json", "--content", "-"],
        input_text=md_body,
    )
    return {"written": True, "target": workspace_url}


def _find_all_heading_ids(doc_url: str, heading_text: str) -> list[tuple[str, bool]]:
    res = _run_lark([
        "docs", "+fetch", "--doc", doc_url,
        "--scope", "outline", "--max-depth", "2",
        "--doc-format", "xml", "--detail", "with-ids", "--format", "json",
    ])
    xml_out = str(((res.get("data") or {}).get("document") or {}).get("content") or "")
    matches = list(re.finditer(r'<(h[12])\s+id="([^"]+)"[^>]*>(.*?)</\1>', xml_out, re.S))
    found: list[tuple[str, bool]] = []
    for idx, m in enumerate(matches):
        plain = re.sub(r"<[^>]+>", "", m.group(3)).strip()
        if plain == heading_text:
            found.append((m.group(2), idx == len(matches) - 1))
    return found


def _find_heading_and_is_last(doc_url: str, heading_text: str) -> tuple[str | None, bool]:
    found = _find_all_heading_ids(doc_url, heading_text)
    if not found:
        return None, True
    return found[0]


def _section_top_block_range(doc_url: str, start_id: str) -> tuple[str, str] | None:
    import xml.etree.ElementTree as ET

    res = _run_lark([
        "docs", "+fetch", "--doc", doc_url,
        "--scope", "section", "--start-block-id", start_id,
        "--doc-format", "xml", "--detail", "with-ids", "--format", "json",
    ])
    frag = str(((res.get("data") or {}).get("document") or {}).get("content") or "").strip()
    if not frag:
        return None
    try:
        root = ET.fromstring(frag)
    except ET.ParseError:
        # Fail closed on malformed XML so we never orphan section body blocks by deleting only start_id.
        return None
    ids = [child.attrib["id"] for child in root if child.attrib.get("id")]
    if not ids:
        return None
    return (ids[0], ids[-1])


def _upsert_alignment_section(doc_url: str, heading_text: str, body_md: str) -> dict[str, Any]:
    clean_body = re.sub(r"^#{1,3}\s+.*\n+", "", body_md.strip(), count=1) if body_md.strip().startswith(f"## {heading_text}") else body_md.strip()
    md_payload = f"## {heading_text}\n\n{clean_body}\n"

    all_matches = _find_all_heading_ids(doc_url, heading_text)
    if len(all_matches) > 1:
        raise PartialWriteError(
            f"Duplicate alignment headings {heading_text!r} found in {doc_url} (count={len(all_matches)}); "
            f"refusing overwrite or silent fallback"
        )
    h_id, is_last = all_matches[0] if all_matches else (None, True)
    if h_id is None:
        try:
            _run_lark(
                ["docs", "+update", "--doc", doc_url, "--command", "append", "--doc-format", "markdown", "--format", "json", "--content", "-"],
                input_text=md_payload,
            )
        except LarkTimeoutError:
            raise
        except Exception as exc:
            if _is_readonly_permission_error(exc):
                raise PrdFallbackAllowedError(str(exc)) from exc
            raise
        return {"action": "appended", "target": doc_url, "heading": heading_text}

    if not is_last:
        raise PrdFallbackAllowedError(
            f"Alignment heading {heading_text!r} exists but is not the last chapter; refusing to overwrite neighboring chapters"
        )

    rng = _section_top_block_range(doc_url, h_id)
    if rng is None:
        raise RuntimeError(f"Cannot resolve block range for existing alignment heading {heading_text!r}")

    # Append new section BEFORE deleting the previous section so an append failure never deletes PRD history.
    try:
        _run_lark(
            ["docs", "+update", "--doc", doc_url, "--command", "append", "--doc-format", "markdown", "--format", "json", "--content", "-"],
            input_text=md_payload,
        )
    except LarkTimeoutError:
        raise
    except Exception as exc:
        if _is_readonly_permission_error(exc):
            raise PrdFallbackAllowedError(str(exc)) from exc
        raise

    # Verify the appended replacement heading actually landed before removing the old chapter.
    try:
        after_headings = _find_all_heading_ids(doc_url, heading_text)
    except Exception as exc:
        raise PartialWriteError(
            f"Appended replacement section {heading_text!r} to {doc_url} but failed to verify readback before deleting old blocks: {exc}"
        ) from exc
    if not any(hid != h_id for hid, _ in after_headings):
        raise PartialWriteError(
            f"Post-append verification did not observe a new {heading_text!r} heading in {doc_url}; "
            f"refusing to delete previous blocks ({rng[0]}..{rng[1]})"
        )

    first_id, last_id = rng
    try:
        if first_id == last_id:
            _run_lark(["docs", "+update", "--doc", doc_url, "--command", "block_delete", "--block-id", first_id, "--format", "json"])
        else:
            _run_lark(["docs", "+update", "--doc", doc_url, "--command", "block_delete", "--start-block-id", first_id, "--end-block-id", last_id, "--format", "json"])
    except Exception as exc:
        raise PartialWriteError(
            f"Appended replacement section {heading_text!r} to {doc_url} but failed to remove previous blocks "
            f"({first_id}..{last_id}): {exc}"
        ) from exc
    return {"action": "replaced", "target": doc_url, "heading": heading_text}


def cmd_init(args: argparse.Namespace) -> int:
    cfg = _load_config()
    with _deliverable_lock(args.deliverable_id):
        rec = _get_record(cfg, args.deliverable_id)
        if rec is not None:
            src_info = None
            if rec.get("workspace_url") and (args.prd_url or args.meeting_url or args.source_text):
                src_info = _write_workspace_source_index(
                    rec["workspace_url"],
                    args.deliverable_id,
                    rec.get("req_id") or args.req_id,
                    prd_url=args.prd_url,
                    meeting_url=args.meeting_url,
                    source_text=args.source_text,
                )
            out: dict[str, Any] = {"ok": True, "created": False, "record": rec}
            if src_info is not None:
                out["source_index"] = src_info
            print(json.dumps(out, ensure_ascii=False))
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
        src_info = None
        if args.prd_url or args.meeting_url or args.source_text:
            src_info = _write_workspace_source_index(
                raw_url,
                args.deliverable_id,
                args.req_id,
                prd_url=args.prd_url,
                meeting_url=args.meeting_url,
                source_text=args.source_text,
            )
        created = _get_record(cfg, args.deliverable_id)
        out = {"ok": True, "created": True, "record": created}
        if src_info is not None:
            out["source_index"] = src_info
        print(json.dumps(out, ensure_ascii=False))
        return 0


def cmd_sync_decisions(args: argparse.Namespace) -> int:
    body_md = Path(args.file).expanduser().read_text(encoding="utf-8").strip()
    if not body_md:
        raise ValueError(f"Decisions file is empty: {args.file}")
    heading = (args.heading or f"需求澄清与对齐记录（{args.deliverable_id}）").strip()
    target_doc = _strip_md_link(args.doc) or ""
    if not target_doc:
        raise ValueError("Missing target PRD --doc URL or token")
    try:
        res = _upsert_alignment_section(target_doc, heading, body_md)
        print(json.dumps({"ok": True, "written_to": "prd", **res}, ensure_ascii=False))
        return 0
    except PrdFallbackAllowedError as exc:
        # Fallback ONLY for confirmed pre-mutation read-only/permission or non-last-chapter refusals.
        fb = _strip_md_link(args.fallback_doc) if args.fallback_doc else None
        if not fb:
            raise
        res = _upsert_alignment_section(fb, heading, body_md)
        print(json.dumps({
            "ok": True,
            "written_to": "fallback",
            "prd_warning": str(exc)[:300],
            **res,
        }, ensure_ascii=False))
        return 0


def _compute_patch_fields(
    rec: dict[str, Any],
    args: argparse.Namespace,
    repo_scope: str | None,
    partial_target_used: bool,
) -> dict[str, Any]:
    current_status = str(rec.get("status") or "").strip().upper()
    allow_reopen = bool(getattr(args, "allow_reopen", False))
    if current_status in TERMINAL_STATUSES and args.status is not None:
        target_status = args.status.strip().upper()
        if target_status != current_status and not allow_reopen:
            raise RuntimeError(
                f"Refusing to downgrade/transition terminal status {current_status} -> {target_status} "
                f"for {args.deliverable_id} (pass --allow-reopen to explicitly reopen)"
            )

    target_entries = _parse_targets(rec.get("targets"))

    fields: dict[str, Any] = {}
    if args.status is not None:
        fields["status"] = [args.status]
    if args.impl_ref is not None:
        fields["impl_ref"] = _strip_md_link(args.impl_ref)
    if args.targets is not None:
        fields["targets"] = args.targets
        target_entries = _parse_targets(args.targets)
    elif partial_target_used and repo_scope:
        _upsert_target_entry(
            target_entries,
            repo=repo_scope,
            branch=args.branch,
            feature_sha=args.feature_sha,
            verified_sha=args.verified_sha,
            deploy_sha=args.deploy_sha,
        )
        fields["targets"] = _format_targets(target_entries)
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
        known_repos = {e["repo"] for e in target_entries if "repo" in e}
        known_repos |= {t for t in (_extract_exec_repo_tag(it) for it in exec_items) if t}
        single_repo_row = bool(repo_scope) and (not known_repos or known_repos == {repo_scope})

        def _drop_scoped_exec(line: str) -> bool:
            if not repo_scope:
                return True
            if _has_repo_tag(line, repo_scope):
                return True
            return single_repo_row and (_extract_exec_repo_tag(line) is None)

        if args.clear_exec_blocker:
            exec_items = [it for it in exec_items if not _drop_scoped_exec(it)]
        if args.blocker_exec is not None:
            msg = args.blocker_exec.strip()
            if repo_scope:
                exec_items = [it for it in exec_items if not _drop_scoped_exec(it)]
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

    return fields


def _normalize_date_for_compare(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        ts = float(val) / 1000.0 if abs(float(val)) > 1e11 else float(val)
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s:
        return None
    if s.isdigit() and len(s) >= 10:
        ts = float(s) / 1000.0 if len(s) >= 13 else float(s)
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
    m = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return s


def _verify_patch_readback(updated: dict[str, Any] | None, fields: dict[str, Any]) -> bool:
    if not updated:
        return False
    for key, expected in fields.items():
        actual = updated.get(key)
        if key == "status":
            want = expected[0] if isinstance(expected, list) and expected else expected
            if str(actual or "").strip() != str(want or "").strip():
                return False
        elif key in ("targets", "blocker", "impl_ref"):
            if str(actual or "").strip() != str(expected or "").strip():
                return False
        elif key in ("提测日期", "上线日期"):
            want_date = _normalize_date_for_compare(expected)
            got_date = _normalize_date_for_compare(actual)
            if want_date != got_date:
                return False
    return True


def cmd_patch(args: argparse.Namespace) -> int:
    partial_target_used = any(
        v is not None for v in (args.branch, args.feature_sha, args.verified_sha, args.deploy_sha)
    )
    if partial_target_used and not args.repo:
        raise ValueError("--branch/--feature-sha/--verified-sha/--deploy-sha require --repo <repo>")
    if partial_target_used and args.targets is not None:
        raise ValueError("Cannot combine full --targets overwrite with partial --repo target flags")

    cfg = _load_config()
    repo_scope = args.repo.strip() if args.repo and args.repo.strip() else None

    with _deliverable_lock(args.deliverable_id):
        last_err: Exception | None = None
        for attempt in range(1, PATCH_MAX_ATTEMPTS + 1):
            rec = _get_record(cfg, args.deliverable_id)
            if rec is None:
                raise RuntimeError(f"Record not found: {args.deliverable_id}")

            fields = _compute_patch_fields(rec, args, repo_scope, partial_target_used)
            if not fields:
                print(json.dumps({"ok": True, "updated": False, "record": rec}, ensure_ascii=False))
                return 0

            payload = json.dumps({"update_records": {rec["record_id"]: fields}}, ensure_ascii=False)
            try:
                # Disable blind 1254291 retry inside _run_lark so contention always re-reads & re-merges fresh state.
                _run_lark([
                    "base", "+record-batch-update",
                    "--base-token", cfg["base_token"],
                    "--table-id", cfg["table_id"],
                    "--json", payload,
                ], retry_1254291=False)
            except LarkTimeoutError as exc:
                # Reconcile remote state once; fail closed if unconfirmed to prevent an overlapping late write clobber.
                reconciled = _get_record(cfg, args.deliverable_id)
                if _verify_patch_readback(reconciled, fields):
                    print(json.dumps({
                        "ok": True,
                        "updated": True,
                        "reconciled_after_timeout": True,
                        "patched_fields": sorted(fields.keys()),
                        "record": reconciled,
                    }, ensure_ascii=False))
                    return 0
                raise LarkTimeoutError(
                    f"Write timed out and remote readback did not confirm patch for {args.deliverable_id}; "
                    f"refusing automatic retry to avoid overlapping clobber ({exc})"
                ) from exc
            except RuntimeError as exc:
                if "1254291" in str(exc) and attempt < PATCH_MAX_ATTEMPTS:
                    last_err = exc
                    _sleep_bounded(0.4 * attempt)
                    continue
                raise

            updated = _get_record(cfg, args.deliverable_id)
            if _verify_patch_readback(updated, fields):
                print(json.dumps({
                    "ok": True,
                    "updated": True,
                    "patched_fields": sorted(fields.keys()),
                    "record": updated,
                }, ensure_ascii=False))
                return 0

            last_err = RuntimeError(
                f"Readback verification mismatch for {args.deliverable_id} on attempt {attempt} "
                f"(fields={sorted(fields.keys())})"
            )
            if attempt < PATCH_MAX_ATTEMPTS:
                _sleep_bounded(0.3 * attempt)
                continue

        raise last_err or RuntimeError(f"Patch failed after {PATCH_MAX_ATTEMPTS} attempts: {args.deliverable_id}")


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


def _list_all_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    offset = 0
    while True:
        res = _run_lark([
            "base", "+record-list",
            "--base-token", cfg["base_token"],
            "--table-id", cfg["table_id"],
            "--limit", "200",
            "--offset", str(offset),
            "--json",
        ])
        data = res.get("data") or {}
        rows = data.get("data") or []
        for idx in range(len(rows)):
            records.append(_row_to_dict(data, idx))
        if not data.get("has_more"):
            break
        next_off = data.get("next_offset")
        if next_off is None or int(next_off) <= offset:
            break
        offset = int(next_off)
    return records


def _sha_matches(a: str, b: str) -> bool:
    if not a or not b or a == "-" or b == "-":
        return False
    a_l, b_l = a.lower(), b.lower()
    return a_l.startswith(b_l) or b_l.startswith(a_l)


def _git_out(repo_dir: Path, git_args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *git_args],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.returncode, proc.stdout.strip()
    except subprocess.TimeoutExpired:
        return -1, ""


def _resolve_local_repo(repo_name: str, search_roots: list[Path]) -> Path | None:
    candidates_names = (repo_name, f"{repo_name}-gerrit")
    for root in search_roots:
        if not root.exists():
            continue
        if (root / ".git").exists() and root.name in candidates_names:
            return root
        for cname in candidates_names:
            sub = root / cname
            if (sub / ".git").exists():
                return sub
    return None


def _fetch_latest_doc_rev(doc_url: str) -> str | None:
    res = _run_lark(["docs", "+fetch", "--doc", doc_url, "--scope", "outline", "--max-depth", "1"])
    data = res.get("data") or {}
    rev = data.get("revision_id")
    if rev is None and isinstance(data.get("document"), dict):
        rev = data["document"].get("revision_id")
    return str(rev) if rev is not None else None


def _reconcile_record(
    rec: dict[str, Any],
    search_roots: list[Path],
    check_rev: bool = False,
) -> dict[str, Any]:
    did = str(rec.get("deliverable_id") or "")
    status = str(rec.get("status") or "UNKNOWN")
    title = str(rec.get("title") or "")
    signals: list[str] = []

    exec_b, rel_b = _split_blockers(rec.get("blocker"))
    if exec_b:
        signals.append(f"EXEC_BLOCKED({len(exec_b)})")
    if rel_b:
        signals.append(f"RELEASE_BLOCKER({len(rel_b)})")

    entries = [e for e in _parse_targets(rec.get("targets")) if "repo" in e]
    if status in ("DELIVERING", "TESTING") and not entries:
        signals.append("NO_TARGETS")

    repo_details: list[dict[str, Any]] = []
    for entry in entries:
        repo = entry["repo"]
        branch = entry.get("branch", "-")
        f_sha = entry.get("feature", "-")
        v_sha = entry.get("verified", "-")
        d_sha = entry.get("deploy", "-")
        local_head: str | None = None

        if status == "TESTING":
            if v_sha == "-" or (f_sha != "-" and not _sha_matches(f_sha, v_sha)):
                signals.append(f"{repo}:UNVERIFIED_SHA(feature={f_sha},verified={v_sha})")
            if d_sha == "-":
                signals.append(f"{repo}:MISSING_DEPLOY_SHA")

        local_dir = _resolve_local_repo(repo, search_roots)
        if local_dir and branch and branch != "-":
            for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
                rc, out = _git_out(local_dir, ["rev-parse", ref])
                if rc == 0 and out:
                    local_head = out
                    break
            if local_head and f_sha != "-" and not _sha_matches(f_sha, local_head):
                rc_anc, _ = _git_out(local_dir, ["merge-base", "--is-ancestor", f_sha, local_head])
                if rc_anc == 0:
                    signals.append(f"{repo}:LOCAL_AHEAD({f_sha}->{local_head[:7]})")
                else:
                    signals.append(f"{repo}:HEAD_DRIFT(ledger={f_sha},local={local_head[:7]})")

        repo_details.append({
            "repo": repo,
            "branch": branch,
            "feature": f_sha,
            "verified": v_sha,
            "deploy": d_sha,
            "local_head": local_head[:7] if local_head else None,
        })

    if check_rev and rec.get("impl_ref"):
        for m in IMPL_REV_RE.finditer(str(rec["impl_ref"])):
            doc_url, locked_rev = m.group(1), m.group(2)
            try:
                latest_rev = _fetch_latest_doc_rev(doc_url)
            except LarkTimeoutError:
                signals.append(f"IMPL_REV_CHECK_TIMEOUT(locked={locked_rev})")
            except Exception:
                signals.append(f"IMPL_REV_CHECK_FAILED(locked={locked_rev})")
            else:
                if latest_rev is None:
                    signals.append(f"IMPL_REV_CHECK_MISSING(locked={locked_rev})")
                elif latest_rev != locked_rev:
                    signals.append(f"IMPL_REV_DRIFT({locked_rev}->{latest_rev})")

    non_release_signals = [s for s in signals if not s.startswith("RELEASE_BLOCKER(")]
    if exec_b:
        health = "BLOCKED"
    elif non_release_signals:
        health = "DRIFT"
    else:
        health = "OK"

    return {
        "deliverable_id": did,
        "status": status,
        "title": title,
        "health": health,
        "signals": signals,
        "targets": repo_details,
        "提测日期": rec.get("提测日期"),
    }


def cmd_status(args: argparse.Namespace) -> int:
    cfg = _load_config()
    all_recs = _list_all_records(cfg)
    selected = (
        all_recs
        if args.all
        else [r for r in all_recs if str(r.get("status") or "") not in TERMINAL_STATUSES]
    )
    roots: list[Path] = []
    if args.repo_root:
        roots.append(Path(args.repo_root).expanduser().resolve())
    roots.extend([Path.cwd().resolve(), (Path.home() / "IdeaProjects").resolve()])

    items = [_reconcile_record(r, roots, check_rev=args.check_rev) for r in selected]
    if args.as_json:
        print(json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=False, indent=2))
        return 0

    if not items:
        print("No active deliverables in Base ledger.")
        return 0
    for it in items:
        sig_str = ", ".join(it["signals"]) if it["signals"] else "aligned"
        print(f"[{it['health']:7s}] {it['deliverable_id']} ({it['status']}) {it['title']} -> {sig_str}")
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
    p_init.add_argument("--prd-url", default=None, help="Original PRD URL saved as live link on workspace root doc")
    p_init.add_argument("--meeting-url", default=None, help="Optional meeting notes URL saved alongside PRD link")
    p_init.add_argument("--source-text", default=None, help="Optional brief requirement text when no PRD URL exists")
    p_init.set_defaults(func=cmd_init)

    p_sd = sub.add_parser("sync-decisions", help="Idempotently write/update alignment record as last chapter of PRD")
    p_sd.add_argument("deliverable_id")
    p_sd.add_argument("--doc", required=True, help="Original PRD URL or token")
    p_sd.add_argument("--file", required=True, help="Markdown file containing confirmed alignment summary")
    p_sd.add_argument("--heading", default=None, help="Override section heading (default: 需求澄清与对齐记录（<deliverable_id>）)")
    p_sd.add_argument("--fallback-doc", default=None, help="Workspace doc URL used if original PRD is read-only")
    p_sd.set_defaults(func=cmd_sync_decisions)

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
    p_patch.add_argument("--allow-reopen", action="store_true", help="Explicitly authorize transitioning out of CLOSED/CANCELLED/RELEASED")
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

    p_stat = sub.add_parser("status", help="0-Token read-only reconciliation across active deliverables")
    p_stat.add_argument("--all", action="store_true", help="Include CLOSED/CANCELLED/RELEASED rows")
    p_stat.add_argument("--repo-root", default=None, help="Local workspace root to probe Git branches")
    p_stat.add_argument("--check-rev", action="store_true", help="Also probe Feishu doc revision_id drift")
    p_stat.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    p_stat.set_defaults(func=cmd_status)

    args = parser.parse_args()
    total_deadline = float(os.environ.get("FLOW_LARK_DEADLINE_SEC", "90"))
    try:
        with lark_timeout_budget(call_timeout=DEFAULT_LARK_TIMEOUT_SEC, total_deadline_sec=total_deadline):
            return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
