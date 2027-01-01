from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OK_AGY_STATUSES = frozenset({"OK", "SUCCESS", "SUCCEEDED", "COMPLETED", "DONE"})
BAD_AGY_STATUSES = frozenset({"ERROR", "FAILED", "FAIL", "TIMEOUT", "CANCELLED", "CANCELED"})
MAX_DIAGNOSTIC_CHARS = 65_536

_ACTIVE_PGRPS_LOCK = threading.RLock()
_ACTIVE_PGRPS: dict[int, subprocess.Popen[str]] = {}
_CANCELLED = False


class CancelledError(RuntimeError):
    """Raised when an adapter subprocess launch is attempted after cancellation began."""


def reset_cancellation() -> None:
    """Reset module-level cancellation flag (intended for test isolation)."""
    global _CANCELLED
    with _ACTIVE_PGRPS_LOCK:
        _CANCELLED = False


@dataclass
class AgentResult:
    provider: str
    ok: bool
    data: dict[str, Any] | None
    raw_stdout: str
    raw_stderr: str
    duration_sec: float
    error: str | None = None
    conversation_id: str | None = None


def _pgrp_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_pgrp(proc: subprocess.Popen[str], pgid: int, grace_sec: float = 5.0) -> None:
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgrp_alive(pgid):
            return
        time.sleep(0.05)
    if _pgrp_alive(pgid) or proc.poll() is None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _clip_diag(text: str, limit: int = MAX_DIAGNOSTIC_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n... [DIAGNOSTIC OUTPUT CLIPPED] ...\n" + text[-half:]


def terminate_all_active_pgrps(grace_sec: float = 2.0, *, cancel: bool = True) -> None:
    """Mark cancellation under lock first so queued worker threads cannot spawn new children,
    then terminate (TERM->KILL) all active subprocess groups."""
    global _CANCELLED
    with _ACTIVE_PGRPS_LOCK:
        if cancel:
            _CANCELLED = True
        active = list(_ACTIVE_PGRPS.items())
    if not active:
        return
    for pgid, _proc in active:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    deadline = time.monotonic() + max(0.0, grace_sec)
    while time.monotonic() < deadline:
        if all(proc.poll() is not None and not _pgrp_alive(pgid) for pgid, proc in active):
            break
        time.sleep(0.05)
    for pgid, proc in active:
        if _pgrp_alive(pgid) or proc.poll() is None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
    for pgid, proc in active:
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        with _ACTIVE_PGRPS_LOCK:
            _ACTIVE_PGRPS.pop(pgid, None)


def run_subprocess_in_pgrp(
    cmd: list[str] | str,
    *,
    cwd: str | Path,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
    shell: bool = False,
    grace_sec: float = 5.0,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess in its own process group and kill the entire group on timeout/cancel."""
    with _ACTIVE_PGRPS_LOCK:
        if _CANCELLED:
            raise CancelledError("subprocess launch blocked: shutdown/cancellation already in progress")
        proc = subprocess.Popen(
            cmd,
            shell=shell,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        pgid = proc.pid
        _ACTIVE_PGRPS[pgid] = proc
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=proc.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
        )
    except subprocess.TimeoutExpired:
        _terminate_pgrp(proc, pgid, grace_sec=grace_sec)
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            pass
        raise
    except BaseException:
        _terminate_pgrp(proc, pgid, grace_sec=grace_sec)
        raise
    finally:
        if proc.poll() is None or _pgrp_alive(pgid):
            _terminate_pgrp(proc, pgid, grace_sec=min(grace_sec, 1.0))
        with _ACTIVE_PGRPS_LOCK:
            _ACTIVE_PGRPS.pop(pgid, None)


def _validate_value(val: Any, schema: dict[str, Any], path: str = "$") -> str | None:
    expected_type = schema.get("type")
    if expected_type is not None:
        if expected_type == "object" and not isinstance(val, dict):
            return f"{path}: expected object, got {type(val).__name__}"
        if expected_type == "array" and not isinstance(val, list):
            return f"{path}: expected array, got {type(val).__name__}"
        if expected_type == "string" and not isinstance(val, str):
            return f"{path}: expected string, got {type(val).__name__}"
        if expected_type == "integer" and (not isinstance(val, int) or isinstance(val, bool)):
            return f"{path}: expected integer, got {type(val).__name__}"
        if expected_type == "number" and (not isinstance(val, (int, float)) or isinstance(val, bool)):
            return f"{path}: expected number, got {type(val).__name__}"
        if expected_type == "boolean" and not isinstance(val, bool):
            return f"{path}: expected boolean, got {type(val).__name__}"
        if expected_type == "null" and val is not None:
            return f"{path}: expected null, got {type(val).__name__}"

    if "enum" in schema and val not in schema["enum"]:
        return f"{path}: value {val!r} not in enum {schema['enum']}"

    if isinstance(val, dict):
        for req_key in schema.get("required", ()):
            if req_key not in val:
                return f"{path}: missing required key {req_key!r}"
        props = schema.get("properties")
        if isinstance(props, dict):
            if schema.get("additionalProperties") is False:
                extra = [k for k in val if k not in props]
                if extra:
                    return f"{path}: unexpected additional properties {extra}"
            for k, sub_schema in props.items():
                if k in val and isinstance(sub_schema, dict):
                    err = _validate_value(val[k], sub_schema, f"{path}.{k}")
                    if err:
                        return err

    if isinstance(val, list) and isinstance(schema.get("items"), dict):
        item_schema = schema["items"]
        for idx, item in enumerate(val):
            err = _validate_value(item, item_schema, f"{path}[{idx}]")
            if err:
                return err

    return None


def validate_against_schema(data: Any, schema_path: Path) -> str | None:
    if not schema_path.is_file():
        return f"schema file missing: {schema_path}"
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"schema load error: {exc}"
    if not isinstance(schema, dict) or not schema or "type" not in schema:
        return f"schema is empty or missing root 'type': {schema_path}"
    return _validate_value(data, schema, "$")


def _parse_agy_terminal_envelope(raw_stdout: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse and validate the authoritative AGY terminal JSON/stream-json envelope ONCE.
    Returns (validated_terminal_dict, error_message).
    Never extracts payload from non-terminal stream events (init/step_update) or error envelopes."""
    stripped = raw_stdout.strip()
    if not stripped:
        return None, "agy 输出为空"

    # 1. Detect NDJSON stream-json mode first: if any event object is present, ONLY event=="result" is valid.
    saw_stream_event = False
    stream_result: dict[str, Any] | None = None
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("event") in ("init", "step_update", "result"):
            saw_stream_event = True
            if obj.get("event") == "result":
                res_obj = obj.get("result")
                if isinstance(res_obj, dict):
                    stream_result = res_obj
                else:
                    stream_result = {}

    if saw_stream_event:
        if not isinstance(stream_result, dict) or len(stream_result) == 0:
            return None, "agy stream-json 缺少有效 result 终态"
        terminal = stream_result
    else:
        # 2. Standard --output-format json mode: parse whole output or decode top-level JSON objects
        #    (handles leading warning lines before a pretty-printed JSON envelope).
        terminal = None
        try:
            whole = json.loads(stripped)
            if isinstance(whole, dict):
                terminal = whole
        except json.JSONDecodeError:
            decoder = json.JSONDecoder()
            idx = 0
            decoded_dicts: list[dict[str, Any]] = []
            while idx < len(stripped):
                brace = stripped.find("{", idx)
                if brace == -1:
                    break
                try:
                    obj, end = decoder.raw_decode(stripped, brace)
                    if isinstance(obj, dict):
                        decoded_dicts.append(obj)
                    idx = max(end, brace + 1)
                except json.JSONDecodeError:
                    idx = brace + 1
            if decoded_dicts:
                # Fail closed if any top-level envelope reported an error/bad status
                for d in decoded_dicts:
                    if "status" in d:
                        st_u = str(d.get("status") or "").strip().upper()
                        if st_u in BAD_AGY_STATUSES:
                            return d, f"agy 返回非成功终态 status={d.get('status')}: {d.get('error') or ''}".strip(": ")
                    if d.get("error") is not None and str(d.get("error")).strip():
                        return d, f"agy 返回错误: {str(d.get('error')).strip()}"
                terminal = decoded_dicts[-1]

        if not isinstance(terminal, dict) or len(terminal) == 0:
            return None, "agy 输出中未找到有效的非空 JSON 终态信封"

    # 3. Strictly require explicit terminal status in OK_AGY_STATUSES and no error field.
    raw_status = str(terminal.get("status") or "").strip()
    upper = raw_status.upper()
    if not raw_status:
        return terminal, "agy 终态缺少 status 字段"
    if upper in BAD_AGY_STATUSES or upper not in OK_AGY_STATUSES:
        err_detail = str(terminal.get("error") or "").strip()
        return terminal, f"agy 返回非成功终态 status={raw_status}" + (
            f": {err_detail}" if err_detail else ""
        )

    err_field = terminal.get("error")
    if err_field is not None and str(err_field).strip():
        return terminal, f"agy 返回错误: {str(err_field).strip()}"

    return terminal, None


def _parse_strict_json_object(text: str) -> dict[str, Any] | None:
    """Strictly parse a single top-level JSON object (direct JSON or a single outer fenced block).
    Rejects JSON arrays, primitives, multiple blocks, or arbitrary embedded fragments."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", stripped)
    if m:
        try:
            obj = json.loads(m.group(1).strip())
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _extract_from_validated_terminal(
    terminal: dict[str, Any], required_keys: tuple[str, ...]
) -> dict[str, Any] | None:
    """Extract structured JSON strictly from validated terminal payload fields.
    Requires a top-level dict (rejects arrays like [p0_obj, lgtm_obj] or embedded fragments)."""
    for field in ("structured_output", "response", "final_response", "output"):
        if field not in terminal:
            continue
        val = terminal[field]
        if isinstance(val, dict):
            return val if all(k in val for k in required_keys) else None
        if isinstance(val, str) and val.strip():
            parsed = _parse_strict_json_object(val)
            if isinstance(parsed, dict) and all(k in parsed for k in required_keys):
                return parsed
            return None
    return None


def _build_hook_env(
    *, skip_java_hook: bool, hook_files: list[str] | None = None
) -> dict[str, str]:
    """Return a clean subprocess env with explicit Java Quality Hook controls."""
    env = os.environ.copy()
    for key in (
        "SKIP_JAVA_QUALITY_HOOK",
        "JAVA_QUALITY_HOOK_FILES",
        "JAVA_QUALITY_HOOK_FILES_FILE",
    ):
        env.pop(key, None)
    if skip_java_hook:
        env["SKIP_JAVA_QUALITY_HOOK"] = "1"
    elif hook_files:
        cleaned = [f.strip() for f in dict.fromkeys(hook_files) if f and f.strip()]
        if cleaned:
            env["JAVA_QUALITY_HOOK_FILES"] = "\n".join(cleaned)
    return env


def _try_parse_json(text: str) -> Any | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    # Try fenced ```json ... ``` blocks (prefer the last block)
    blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)```", stripped)
    for block in reversed(blocks):
        try:
            return json.loads(block.strip())
        except json.JSONDecodeError:
            continue

    # Try single-line JSON envelopes (e.g. warning lines followed by a JSON line)
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue

    return None


def extract_structured_json(
    raw_text: str, required_keys: tuple[str, ...]
) -> dict[str, Any] | None:
    """Extract target JSON object, unwrapping CLI envelope fields if present."""

    def _unwrap(obj: Any, depth: int = 0) -> dict[str, Any] | None:
        if depth > 5:
            return None
        if isinstance(obj, str):
            nested = _try_parse_json(obj)
            return _unwrap(nested, depth + 1) if nested is not None else None
        if isinstance(obj, dict):
            if all(k in obj for k in required_keys):
                return obj
            for wrapper_key in (
                "structured_output",
                "output",
                "result",
                "response",
                "final_response",
                "text",
                "content",
                "message",
                "data",
            ):
                if wrapper_key in obj:
                    found = _unwrap(obj[wrapper_key], depth + 1)
                    if found is not None:
                        return found
        if isinstance(obj, list):
            for item in reversed(obj):
                found = _unwrap(item, depth + 1)
                if found is not None:
                    return found
        return None

    parsed = _try_parse_json(raw_text)
    if parsed is not None:
        found = _unwrap(parsed)
        if found is not None:
            return found

    # Fallback: scan '{' positions outermost-first and keep the first matching object
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(raw_text):
        brace = raw_text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(raw_text, brace)
            found = _unwrap(obj)
            if found is not None:
                return found
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1
    return None


def _find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    raise FileNotFoundError(
        f"找不到命令 '{name}'，请确认已安装并在 PATH 中。"
    )


def run_codex_review(
    repo_dir: Path,
    prompt: str,
    schema_path: Path,
    model: str | None = "gpt-6.3-astra",
    reasoning_effort: str | None = "medium",
    timeout_sec: int = 600,
) -> AgentResult:
    start = time.monotonic()
    try:
        codex_bin = _find_binary(
            "codex", ("/opt/homebrew/bin/codex", "/usr/local/bin/codex")
        )
    except FileNotFoundError as exc:
        return AgentResult(
            provider="codex",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=0.0,
            error=str(exc),
        )

    with tempfile.NamedTemporaryFile(
        prefix="review-loop-codex-", suffix=".json", delete=False
    ) as out_tmp:
        out_path = Path(out_tmp.name)

    cmd = [codex_bin]
    codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    if (codex_home / "exec-lean.config.toml").is_file():
        cmd.extend(["-p", "exec-lean"])
    cmd.extend([
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--color",
        "never",
        "--output-schema",
        str(schema_path),
        "-o",
        str(out_path),
        "-C",
        str(repo_dir),
    ])
    if model:
        cmd.extend(["-m", model])
    if reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
    cmd.append("-")

    codex_env = _build_hook_env(skip_java_hook=True)
    codex_env["CAVEMAN_DEFAULT_MODE"] = (os.environ.get("GPT_CAVEMAN_MODE") or "").strip() or "off"

    try:
        proc = run_subprocess_in_pgrp(
            cmd,
            cwd=repo_dir,
            env=codex_env,
            input_text=prompt,
            timeout=timeout_sec,
        )
        duration = time.monotonic() - start
        file_content = out_path.read_text(encoding="utf-8") if out_path.exists() else ""

        if proc.returncode != 0:
            return AgentResult(
                provider="codex",
                ok=False,
                data=None,
                raw_stdout=_clip_diag(file_content or proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error=f"codex exec 退出码 {proc.returncode}: {proc.stderr.strip()[:400]}",
            )

        if not file_content.strip():
            return AgentResult(
                provider="codex",
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error="codex 未生成最终结果文件 (-o 输出为空)",
            )

        # Parse strictly from the authoritative -o output file as a single JSON object (never arrays or stdout).
        parsed_file = _parse_strict_json_object(file_content)
        data = (
            parsed_file
            if isinstance(parsed_file, dict) and all(k in parsed_file for k in ("summary", "findings"))
            else None
        )
        if data is None:
            return AgentResult(
                provider="codex",
                ok=False,
                data=None,
                raw_stdout=_clip_diag(file_content),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error="无法从 codex -o 输出文件中解析符合 Schema 的 JSON",
            )
        schema_err = validate_against_schema(data, schema_path)
        if schema_err:
            return AgentResult(
                provider="codex",
                ok=False,
                data=None,
                raw_stdout=_clip_diag(file_content),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error=f"codex 输出不符合 Schema: {schema_err}",
            )
        return AgentResult(
            provider="codex",
            ok=True,
            data=data,
            raw_stdout="",
            raw_stderr="",
            duration_sec=duration,
        )
    except subprocess.TimeoutExpired:
        return AgentResult(
            provider="codex",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=time.monotonic() - start,
            error=f"codex exec 超时（>{timeout_sec}s）",
        )
    finally:
        out_path.unlink(missing_ok=True)


def _prepare_agy_prompt_arg(prompt: str, run_temp_dir: Path | None = None) -> tuple[str, Path | None]:
    """Pass prompt directly via -p when small; spill to temp file if huge."""
    if len(prompt.encode("utf-8")) <= 120_000:
        return prompt, None
    tmp_dir = run_temp_dir or Path(tempfile.gettempdir())
    fd, path_str = tempfile.mkstemp(prefix="review-loop-prompt-", suffix=".md", dir=str(tmp_dir))
    os.close(fd)
    p = Path(path_str)
    p.write_text(prompt, encoding="utf-8")
    return f"请完整读取文件 `{p}` 中的评审/执行指令并严格按要求完成任务。", p


def run_agy_structured(
    repo_dir: Path,
    prompt: str,
    schema_path: Path,
    required_keys: tuple[str, ...],
    model: str = "gemini-4-neon-high",
    role_name: str = "gemini",
    timeout_sec: int = 600,
) -> AgentResult:
    start = time.monotonic()
    try:
        agy_bin = _find_binary("agy", ("~/.local/bin/agy",))
    except FileNotFoundError as exc:
        return AgentResult(
            provider=role_name,
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=0.0,
            error=str(exc),
        )

    prompt_arg, spill_file = _prepare_agy_prompt_arg(prompt)
    cmd = [
        agy_bin,
        "--mode",
        "plan",
        "--model",
        model,
        "--output-format",
        "json",
        "--json-schema",
        str(schema_path),
    ]
    if timeout_sec > 0:
        cmd.extend(["--print-timeout", f"{timeout_sec}s"])
    cmd.extend(["-p", prompt_arg])

    try:
        proc = run_subprocess_in_pgrp(
            cmd,
            cwd=repo_dir,
            env=_build_hook_env(skip_java_hook=True),
            timeout=timeout_sec + 30,
        )
        duration = time.monotonic() - start
        terminal, env_err = _parse_agy_terminal_envelope(proc.stdout)
        if proc.returncode != 0:
            detail = env_err or proc.stderr.strip()[:400] or f"退出码 {proc.returncode}"
            return AgentResult(
                provider=role_name,
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error=f"agy 退出码 {proc.returncode}: {detail}",
            )

        if env_err or terminal is None:
            return AgentResult(
                provider=role_name,
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error=env_err or "agy 终态信封校验失败",
            )

        data = _extract_from_validated_terminal(terminal, required_keys)
        if data is None:
            return AgentResult(
                provider=role_name,
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error="无法从 agy 终态响应中解析符合 Schema 的 JSON",
            )
        schema_err = validate_against_schema(data, schema_path)
        if schema_err:
            return AgentResult(
                provider=role_name,
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error=f"agy ({role_name}) 输出不符合 Schema: {schema_err}",
            )
        return AgentResult(
            provider=role_name,
            ok=True,
            data=data,
            raw_stdout="",
            raw_stderr="",
            duration_sec=duration,
        )
    except subprocess.TimeoutExpired:
        return AgentResult(
            provider=role_name,
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=time.monotonic() - start,
            error=f"agy ({role_name}) 超时（>{timeout_sec}s）",
        )
    finally:
        if spill_file is not None:
            spill_file.unlink(missing_ok=True)


def run_agy_fixer(
    repo_dir: Path,
    prompt: str,
    model: str = "gemini-4-neon-high",
    mode: str = "accept-edits",
    timeout_sec: int = 600,
    conversation_id: str | None = None,
    hook_files: list[str] | None = None,
) -> AgentResult:
    start = time.monotonic()
    try:
        agy_bin = _find_binary("agy", ("~/.local/bin/agy",))
    except FileNotFoundError as exc:
        return AgentResult(
            provider="gemini-fixer",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=0.0,
            error=str(exc),
        )

    prompt_arg, spill_file = _prepare_agy_prompt_arg(prompt)
    cmd = [
        agy_bin,
        "--mode",
        mode,
        "--model",
        model,
        "--output-format",
        "json",
    ]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if timeout_sec > 0:
        cmd.extend(["--print-timeout", f"{timeout_sec}s"])
    cmd.extend(["-p", prompt_arg])

    try:
        proc = run_subprocess_in_pgrp(
            cmd,
            cwd=repo_dir,
            env=_build_hook_env(skip_java_hook=False, hook_files=hook_files),
            timeout=timeout_sec + 30,
        )
        duration = time.monotonic() - start
        terminal, env_error = _parse_agy_terminal_envelope(proc.stdout)
        returned_cid = conversation_id
        response_text = ""
        if isinstance(terminal, dict):
            if terminal.get("conversation_id"):
                returned_cid = str(terminal["conversation_id"])
            if isinstance(terminal.get("response"), str):
                response_text = terminal["response"].strip()

        if proc.returncode != 0 or env_error or terminal is None:
            err_msg = env_error or proc.stderr.strip()[:400] or f"退出码 {proc.returncode}"
            return AgentResult(
                provider="gemini-fixer",
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error=f"agy fixer 失败 ({proc.returncode}): {err_msg}",
                conversation_id=returned_cid,
            )
        if not response_text:
            return AgentResult(
                provider="gemini-fixer",
                ok=False,
                data=None,
                raw_stdout=_clip_diag(proc.stdout),
                raw_stderr=_clip_diag(proc.stderr),
                duration_sec=duration,
                error="agy fixer 返回空响应",
                conversation_id=returned_cid,
            )
        return AgentResult(
            provider="gemini-fixer",
            ok=True,
            data={"output": response_text},
            raw_stdout=_clip_diag(response_text),
            raw_stderr="",
            duration_sec=duration,
            conversation_id=returned_cid,
        )
    except subprocess.TimeoutExpired:
        return AgentResult(
            provider="gemini-fixer",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=time.monotonic() - start,
            error=f"agy fixer 超时（>{timeout_sec}s）",
            conversation_id=conversation_id,
        )
    finally:
        if spill_file is not None:
            spill_file.unlink(missing_ok=True)
