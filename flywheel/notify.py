"""Feishu Card 2.0 notifier locked strictly to `lark-cli --as bot --user-id <SELF_OPEN_ID>`."""
from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flywheel.config import AppConfig
from flywheel.privacy import redact_text

SGT = timezone(timedelta(hours=8))
MAX_CARD_BYTES = 16_384


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj, max_chars=2400)
    if isinstance(obj, list):
        return [_redact_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: (_redact_obj(v) if k != "url" else v) for k, v in obj.items()}
    return obj


def build_card(
    *,
    title: str,
    subtitle: str = "",
    color: str = "blue",
    tag: str = "",
    metrics: Optional[List[Tuple[str, str]]] = None,
    body_md: str = "",
    action_label: str = "",
    action_url: str = "",
    ref: str = "",
) -> Dict[str, Any]:
    """Construct a clean Feishu Card 2.0 compliant with P0-P7 visual hygiene."""
    elements: List[Dict[str, Any]] = []
    if metrics:
        cols = [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "elements": [
                    {"tag": "markdown", "content": f"<font color='grey'>{k}</font>\n**{v}**"}
                ],
            }
            for k, v in metrics[:3]
        ]
        flex = "bisect" if len(cols) == 2 else ("trisect" if len(cols) == 3 else "none")
        elements.append({
            "tag": "column_set",
            "flex_mode": flex,
            "background_style": "grey",
            "horizontal_spacing": "small",
            "columns": cols,
        })

    if body_md:
        elements.append({"tag": "markdown", "content": body_md[:3200]})

    if action_label and action_url and action_url.startswith("https://github.com/"):
        elements.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": action_label},
            "type": "primary",
            "behaviors": [{"type": "open_url", "default_url": action_url}],
        })

    ts = datetime.now(SGT).strftime("%Y-%m-%d %H:%M SGT")
    footer = f"dev-flywheel · {ts}" + (f" · {ref}" if ref else "")
    elements.append({"tag": "markdown", "content": f"<font color='grey'>{footer}</font>", "text_size": "notation"})

    header: Dict[str, Any] = {
        "title": {"tag": "plain_text", "content": title[:120]},
        "template": color,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle[:120]}
    if tag:
        header["text_tag_list"] = [
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": tag[:24]}, "color": color}
        ]

    card = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default", "summary": {"content": title[:120]}},
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "vertical_spacing": "medium",
            "elements": elements,
        },
    }
    return _redact_obj(card)


def build_pr_card(
    *,
    proposal_id: str,
    target: str,
    fix_layer: str,
    summary: str,
    hypothesis: str,
    counter_risk: str,
    diff_stat: str,
    pr_url: str,
) -> Dict[str, Any]:
    body = (
        f"**问题与改动**\n{summary}\n\n"
        f"**改进假设**：{hypothesis}\n"
        f"**反向风险**：{counter_risk}\n"
        f"**变更范围**：`{diff_stat.splitlines()[-1] if diff_stat else 'see PR'}`\n"
        f"<font color='grey'>本地溯源：`dev-flywheel show {proposal_id}`</font>"
    )
    return build_card(
        title=f"[待审批 PR] {target} · {proposal_id}",
        subtitle="飞轮自动取证与补丁生成（手机 30s 审阅合入）",
        color="blue",
        tag=fix_layer,
        metrics=[("提案编号", proposal_id), ("目标", target), ("路由层级", fix_layer)],
        body_md=body,
        action_label="查看 GitHub PR 并合入",
        action_url=pr_url,
        ref=proposal_id,
    )


def build_status_card(
    *,
    title: str,
    color: str,
    tag: str,
    metrics: List[Tuple[str, str]],
    body_md: str,
    action_label: str = "",
    action_url: str = "",
    ref: str = "",
) -> Dict[str, Any]:
    return build_card(
        title=title,
        color=color,
        tag=tag,
        metrics=metrics,
        body_md=body_md,
        action_label=action_label,
        action_url=action_url,
        ref=ref,
    )


def notify_macos_fallback(title: str, message: str) -> None:
    """Local macOS banner fallback when bot delivery fails so issues never go silently unnoticed."""
    script = f'display notification {json.dumps(message[:160])} with title {json.dumps(title[:60])}'
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5, check=False)


def send_personal_card(
    cfg: AppConfig,
    card: Dict[str, Any],
    dedup_key: str,
    *,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """Send Feishu Card 2.0 strictly as bot DM to whitelisted self open_id via stdin."""
    uid = cfg.feishu_user_open_id
    if not uid or not uid.startswith("ou_"):
        return False, "feishu_user_open_id_not_configured"

    safe_card = _redact_obj(card)
    payload = json.dumps(safe_card, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > MAX_CARD_BYTES:
        return False, f"card_exceeds_16kb:{len(payload.encode('utf-8'))}"

    idem = "fw-" + hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:32]
    cmd = [
        cfg.lark_cli_bin,
        "im",
        "+messages-send",
        "--as", "bot",
        "--user-id", uid,
        "--msg-type", "interactive",
        "--idempotency-key", idem,
        "--content", "-",
    ]
    if dry_run:
        cmd.append("--dry-run")

    try:
        res = subprocess.run(cmd, input=payload, text=True, capture_output=True, timeout=20, check=False)
    except subprocess.TimeoutExpired:
        notify_macos_fallback("dev-flywheel 通知超时", "lark-cli --as bot 发送超时（可能 Keychain 锁屏阻塞）")
        return False, "lark_cli_timeout"
    except OSError as exc:
        return False, f"lark_cli_exec_error:{exc}"

    if res.returncode != 0:
        err = (res.stderr or res.stdout)[:240]
        if not dry_run:
            notify_macos_fallback("dev-flywheel 飞书推送失败", err)
        return False, f"lark_cli_rc_{res.returncode}:{err}"

    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return False, f"non_json_response:{res.stdout[:160]}"

    if data.get("ok") is False:
        err = str(data.get("error") or data)[:240]
        if not dry_run:
            notify_macos_fallback("dev-flywheel 飞书接口拒绝", err)
        return False, err

    if dry_run:
        return True, "dry_run_ok"
    msg_id = str((data.get("data") or {}).get("message_id") or "")
    return (True, msg_id) if msg_id else (False, f"missing_message_id:{res.stdout[:160]}")


def append_wiki_weekly_log(cfg: AppConfig, iso_week: str, summary_text: str, *, dry_run: bool = False) -> Tuple[bool, str]:
    """Optional Feishu Wiki cloud persistence: append weekly digest & quality metrics directly to user's Feishu Wiki."""
    doc = cfg.feishu_wiki_doc
    if not doc:
        return False, "feishu_wiki_doc_not_configured"
    safe = redact_text(summary_text, max_chars=1800)
    paras = [f"<p><b>[{iso_week}] 开发与交付质量周度复盘</b></p>"]
    for raw_ln in safe.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        esc = ln.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        paras.append(f"<p>{esc}</p>")
    xml = "".join(paras)
    if dry_run:
        return True, "wiki_dry_run"
    cmd = [
        cfg.lark_cli_bin, "docs", "+update",
        "--doc", doc, "--as", "user",
        "--command", "append", "--doc-format", "xml",
        "--content", "-",
    ]
    try:
        res = subprocess.run(cmd, input=xml, text=True, capture_output=True, timeout=20, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"wiki_sync_error:{exc}"
    if res.returncode != 0:
        return False, (res.stderr or res.stdout)[:200]
    return True, "wiki_appended"
