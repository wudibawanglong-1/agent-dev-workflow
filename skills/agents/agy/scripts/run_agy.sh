#!/usr/bin/env bash
set -euo pipefail

# Unified Antigravity CLI (agy) delegation wrapper.
# Features:
# - Uses --output-format stream-json to extract conversation_id (even on mid-run timeout), response text, and usage stats.
# - Guards against multi-hour silent hangs with a process-group idle watchdog (default AGY_IDLE_TIMEOUT=45m).
# - Supports --conversation <id> for hot-session reuse (rejects mixing with new --worktree).
# - Auto-skips repo/Java Quality Hook in plan mode; cleanly unsets inherited hook env vars.
# - Supports --worktree <name> for zero-friction ephemeral git worktree isolation (Option 3.B).
# - Records lightweight metrics to ${ORCH_METRICS_DB:-$HOME/.local/share/agent-orch/metrics.sqlite} and trims bulky raw logs on clean success.

WORKTREE_BIN="${HOME}/.agents/skills/orchestrator/scripts/worktree.sh"
STATS_BIN="${HOME}/.agents/skills/orchestrator/scripts/orch_stats.py"

model="gemini-4-neon-high"
model_explicit="0"
mode="plan"
mode_explicit="0"
conversation_id=""
cwd_dir="$(pwd)"
out_dir=""
prompt_file=""
timeout_val="${AGY_DEFAULT_TIMEOUT:-3h}"
idle_timeout_val="${AGY_IDLE_TIMEOUT:-45m}"
skip_hook="auto"
hook_files=""
hook_files_file=""
worktree_name=""
base_ref="HEAD"
keep_logs="0"
save_result=""

usage() {
  cat <<'EOF'
Usage: run_agy.sh [options] [--prompt-file <path>]
If --prompt-file is omitted, prompt is read from stdin.

Options:
  --model <id>              Model ID (default: inherited with --conversation, else gemini-4-neon-high)
  --mode <mode>             plan | accept-edits | auto (default: accept-edits with --worktree, inherited with --conversation, else plan)
  --conversation <id>       Resume an existing AGY conversation ID (cannot combine with --worktree)
  --cwd <dir>               Target working directory (default: current directory)
  --out-dir <dir>           Output artifact directory (default: mktemp in TMPDIR)
  --save-result <path>      Atomically copy result.txt to <path> only on exit=0 and non-empty output
  --prompt-file <path>      File containing delegation prompt
  --timeout <duration>      Wall-clock --print-timeout limit (default: ${AGY_DEFAULT_TIMEOUT:-3h}; pass 0/none to disable)
  --idle-timeout <duration> Idle watchdog limit when no stream-json/stderr activity occurs (default: ${AGY_IDLE_TIMEOUT:-45m}; pass 0/none to disable)
  --skip-repo-hook          Disable repo quality hook for this run (default on in plan mode; alias: --skip-java-hook)
  --enable-repo-hook        Force-enable repo quality hook for this run (alias: --enable-java-hook)
  --hook-files <paths>      Comma/colon-separated file paths or dir prefixes to scope hook checks
  --hook-files-file <file>  File listing scoped paths (one per line)
  --worktree <name>         Create and run inside an ephemeral git worktree (Option 3.B)
  --base-ref <ref>          Base git ref for --worktree (default: HEAD)
  --keep-logs               Keep raw.json and stderr.log even on success
  -h, --help                Show this help
EOF
}

require_arg() {
  if [[ "$2" -lt 2 ]]; then
    echo "Missing value for option: $1" >&2
    exit 2
  fi
}

abspath() {
  python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$1"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) require_arg "$1" "$#"; model="$2"; model_explicit="1"; shift 2 ;;
    --mode) require_arg "$1" "$#"; mode="$2"; mode_explicit="1"; shift 2 ;;
    --conversation) require_arg "$1" "$#"; conversation_id="$2"; shift 2 ;;
    --cwd) require_arg "$1" "$#"; cwd_dir="$2"; shift 2 ;;
    --out-dir) require_arg "$1" "$#"; out_dir="$2"; shift 2 ;;
    --save-result) require_arg "$1" "$#"; save_result="$2"; shift 2 ;;
    --prompt-file) require_arg "$1" "$#"; prompt_file="$2"; shift 2 ;;
    --timeout) require_arg "$1" "$#"; timeout_val="$2"; shift 2 ;;
    --idle-timeout) require_arg "$1" "$#"; idle_timeout_val="$2"; shift 2 ;;
    --skip-repo-hook|--skip-java-hook) skip_hook="1"; shift ;;
    --enable-repo-hook|--enable-java-hook) skip_hook="0"; shift ;;
    --hook-files) require_arg "$1" "$#"; hook_files="$2"; shift 2 ;;
    --hook-files-file) require_arg "$1" "$#"; hook_files_file="$2"; shift 2 ;;
    --worktree) require_arg "$1" "$#"; worktree_name="$2"; shift 2 ;;
    --base-ref) require_arg "$1" "$#"; base_ref="$2"; shift 2 ;;
    --keep-logs) keep_logs="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -n "$conversation_id" && -n "$worktree_name" ]]; then
  echo "Cannot combine --conversation with --worktree; pass --cwd <existing_worktree_dir> when resuming." >&2
  exit 2
fi

parse_duration() {
  local flag="$1" raw="$2"
  if [[ -z "$raw" || "$raw" == "0" || "$raw" == "none" ]]; then
    printf '\t\n'
    return 0
  fi
  python3 - "$flag" "$raw" <<'PY'
import re, sys

flag, raw = sys.argv[1], sys.argv[2].strip()
# Pure numeric seconds (e.g. "90" or "1.5") -> normalize to "<raw>s" for Go duration flags.
if re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", raw):
    sec = float(raw)
    if sec <= 0:
        print("\t")
    else:
        print(f"{sec:g}\t{raw}s")
    sys.exit(0)

# Native Go time.ParseDuration grammar (strict unit case, supports compound like "1h30m", "250ms", ".5s").
unit_mult = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}
token_re = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")
pos = 0
total = 0.0
while pos < len(raw):
    m = token_re.match(raw, pos)
    if not m:
        sys.stderr.write(f"Invalid {flag} duration: {raw}\n")
        sys.exit(2)
    total += float(m.group(1)) * unit_mult[m.group(2)]
    pos = m.end()
if pos == 0:
    sys.stderr.write(f"Invalid {flag} duration: {raw}\n")
    sys.exit(2)
if total <= 0:
    print("\t")
else:
    print(f"{total:g}\t{raw}")
PY
}

# Validate duration flags BEFORE creating out_dir or git worktrees.
timeout_pair="$(parse_duration --timeout "$timeout_val")"
timeout_sec=""
timeout_go=""
if [[ -n "$timeout_pair" ]]; then
  IFS=$'\t' read -r timeout_sec timeout_go <<<"$timeout_pair"
fi
idle_pair="$(parse_duration --idle-timeout "$idle_timeout_val")"
idle_timeout_sec=""
if [[ -n "$idle_pair" ]]; then
  IFS=$'\t' read -r idle_timeout_sec _idle_go <<<"$idle_pair"
fi

if [[ -n "$prompt_file" && ! -f "$prompt_file" ]]; then
  echo "Prompt file not found: $prompt_file" >&2
  exit 2
fi
if [[ -n "$hook_files_file" && ! -f "$hook_files_file" ]]; then
  echo "Hook files list not found: $hook_files_file" >&2
  exit 2
fi

run_cwd="$(abspath "$cwd_dir")"
if [[ ! -d "$run_cwd" ]]; then
  echo "Target --cwd directory does not exist: $run_cwd" >&2
  exit 2
fi

if [[ -z "$out_dir" ]]; then
  out_dir="$(mktemp -d "${TMPDIR:-/tmp}/agy-delegate.XXXXXX")"
else
  mkdir -p "$out_dir"
fi
out_dir="$(abspath "$out_dir")"
if [[ -n "$save_result" ]]; then
  save_result="$(abspath "$save_result")"
fi

# Per-run isolated staging dir inside out_dir so concurrent runs sharing --out-dir
# never clobber each other's prompt, logs, meta.json, exit code, or --save-result.
run_stage="$(mktemp -d "$out_dir/.run.XXXXXX")"
cleanup_run_stage() {
  rm -rf "${run_stage:-}" 2>/dev/null || true
}
trap cleanup_run_stage EXIT

if [[ -n "$prompt_file" ]]; then
  prompt_path="$(abspath "$prompt_file")"
else
  prompt_path="$run_stage/prompt.txt"
  cat >"$prompt_path"
fi

if [[ ! -s "$prompt_path" ]]; then
  echo "Delegation prompt is empty." >&2
  exit 2
fi

if [[ -n "$hook_files_file" ]]; then
  hook_files_file="$(abspath "$hook_files_file")"
fi

worktree_dir=""
worktree_branch=""
worktree_base_sha=""
if [[ -n "$worktree_name" ]]; then
  if [[ ! -x "$WORKTREE_BIN" ]]; then
    echo "Worktree helper not found or not executable: $WORKTREE_BIN" >&2
    exit 2
  fi
  wt_out="$("$WORKTREE_BIN" create --repo "$run_cwd" --name "$worktree_name" --base "$base_ref")"
  worktree_dir="$(printf '%s\n' "$wt_out" | sed -n 's/^worktree_dir=//p' | head -n1)"
  worktree_branch="$(printf '%s\n' "$wt_out" | sed -n 's/^worktree_branch=//p' | head -n1)"
  worktree_base_sha="$(printf '%s\n' "$wt_out" | sed -n 's/^base_sha=//p' | head -n1)"
  if [[ -z "$worktree_dir" || ! -d "$worktree_dir" ]]; then
    echo "Failed to create worktree: $wt_out" >&2
    exit 2
  fi
  run_cwd="$worktree_dir"
fi

# Resolve default mode and model when not explicitly passed:
# - Creating a fresh --worktree is always for edits -> default accept-edits (prevents accidental read-only plan trap).
# - Resuming --conversation inherits the last recorded mode and model from metrics DB if available,
#   preventing accidental model downgrade (e.g. carbon -> neon) during hot-resume.
if [[ -n "$conversation_id" && ( "$mode_explicit" == "0" || "$model_explicit" == "0" ) ]]; then
  prev_session="$(python3 - "$conversation_id" <<'PY' 2>/dev/null || true
import os, sqlite3, sys
from pathlib import Path
env_db = os.environ.get("ORCH_METRICS_DB", "").strip()
db = Path(env_db) if env_db else (Path.home() / ".local/share/agent-orch/metrics.sqlite")
if not env_db and not db.exists() and Path("/tmp/orch-metrics.sqlite").is_file():
    db = Path("/tmp/orch-metrics.sqlite")
if db.is_file():
    conn = sqlite3.connect(str(db), timeout=2.0)
    row = conn.execute(
        "SELECT model, effort_or_mode FROM runs WHERE runner='agy' AND session_id=? ORDER BY id DESC LIMIT 1",
        (sys.argv[1],),
    ).fetchone()
    conn.close()
    if row:
        m = (row[0] or "").strip()
        md = row[1] if row[1] in ("plan", "accept-edits", "auto") else ""
        print(f"{m}\t{md}")
PY
)"
  if [[ -n "$prev_session" ]]; then
    IFS=$'\t' read -r prev_model prev_mode <<<"$prev_session"
    if [[ "$model_explicit" == "0" && -n "${prev_model:-}" ]]; then
      model="$prev_model"
    fi
    if [[ "$mode_explicit" == "0" && -n "${prev_mode:-}" ]]; then
      mode="$prev_mode"
    fi
  fi
fi
if [[ "$mode_explicit" == "0" && -n "$worktree_name" ]]; then
  mode="accept-edits"
fi

# Auto-skip repo/Java quality hook in plan (read-only) mode unless explicitly enabled.
if [[ "$skip_hook" == "auto" ]]; then
  if [[ "$mode" == "plan" ]]; then
    skip_hook="1"
  else
    skip_hook="0"
  fi
fi

# Inline short prompts to save a read_file turn; point to file for long prompts.
prompt_bytes="$(wc -c <"$prompt_path" | tr -d ' ')"
if (( prompt_bytes <= 3500 )); then
  effective_prompt="$(cat "$prompt_path")"
  if [[ "$effective_prompt" == /* ]]; then
    effective_prompt=$'请执行以下委派任务。\n\n'"$effective_prompt"
  fi
else
  effective_prompt="请执行以下委派任务。完整任务说明在文件 ${prompt_path} ，请先完整读取该文件再执行。"
fi

extra_args=()
[[ -n "$conversation_id" ]] && extra_args+=(--conversation "$conversation_id")
if [[ -n "$timeout_go" ]]; then
  extra_args+=(--print-timeout "$timeout_go")
fi

# Always reset inherited repo/Java Hook env vars before applying explicit flags.
env_args=(-u SKIP_REPO_QUALITY_HOOK -u SKIP_JAVA_QUALITY_HOOK -u JAVA_QUALITY_HOOK_FILES -u JAVA_QUALITY_HOOK_FILES_FILE)
[[ "$skip_hook" == "1" ]] && env_args+=(SKIP_REPO_QUALITY_HOOK=1 SKIP_JAVA_QUALITY_HOOK=1)
[[ -n "$hook_files" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES="$hook_files")
[[ -n "$hook_files_file" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES_FILE="$hook_files_file")

cmd=(agy --model "$model" --mode "$mode" --output-format stream-json)
[[ "${#extra_args[@]}" -gt 0 ]] && cmd+=("${extra_args[@]}")
cmd+=(--print "$effective_prompt")

rc=0
start_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"
python3 - "$run_cwd" "${timeout_sec:-0}" "${idle_timeout_sec:-0}" "$run_stage/raw.json" "$run_stage/stderr.log" env ${env_args[@]+"${env_args[@]}"} "${cmd[@]}" <<'PY' &
import os, signal, subprocess, sys, time

cwd = sys.argv[1]
wall_limit = float(sys.argv[2])
# Give agy --print-timeout a 15s grace window to exit cleanly with its own JSON before hard-killing.
hard_wall_limit = (wall_limit + 15.0) if wall_limit > 0 else 0.0
idle_limit = float(sys.argv[3])
stdout_p, stderr_p = sys.argv[4], sys.argv[5]
argv = sys.argv[6:]

cancelled_sig = None

def _on_signal(signum, _frame):
    global cancelled_sig
    if cancelled_sig is None:
        cancelled_sig = signum

signal.signal(signal.SIGTERM, _on_signal)
signal.signal(signal.SIGINT, _on_signal)

def total_output_bytes():
    total = 0
    for p in (stdout_p, stderr_p):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total

def pgrp_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

def terminate_group(proc, pgid):
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None and not pgrp_alive(pgid):
            return
        time.sleep(0.1)
    if pgrp_alive(pgid) or proc.poll() is None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass

timed_out_msg = ""
exit_code = None
proc = None
pgid = None
try:
    with open(stdout_p, "wb") as fout, open(stderr_p, "wb") as ferr:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=fout, stderr=ferr, start_new_session=True)
        pgid = proc.pid
        started = time.monotonic()
        last_activity = started
        last_bytes = 0
        while True:
            if cancelled_sig is not None:
                timed_out_msg = f"\nrun_agy.sh: interrupted by signal {cancelled_sig}\n"
                exit_code = 128 + cancelled_sig
                break
            code = proc.poll()
            if code is not None:
                exit_code = code
                break
            now = time.monotonic()
            cur_bytes = total_output_bytes()
            if cur_bytes != last_bytes:
                last_bytes = cur_bytes
                last_activity = now
            if hard_wall_limit > 0 and (now - started) >= hard_wall_limit:
                timed_out_msg = f"\nrun_agy.sh: command wall timed out after {wall_limit:g}s\n"
                exit_code = 124
                break
            if idle_limit > 0 and (now - last_activity) >= idle_limit:
                timed_out_msg = f"\nrun_agy.sh: command idle timed out after {idle_limit:g}s (no stream-json/stderr growth)\n"
                exit_code = 124
                break
            time.sleep(min(0.5, idle_limit / 4.0 if idle_limit > 0 else 0.5))
finally:
    if proc is not None and pgid is not None:
        if cancelled_sig is not None or exit_code == 124 or proc.poll() is None or pgrp_alive(pgid):
            terminate_group(proc, pgid)
    if timed_out_msg:
        with open(stderr_p, "ab") as ferr_append:
            ferr_append.write(timed_out_msg.encode("utf-8"))

sys.exit(exit_code if exit_code is not None else 1)
PY
watchdog_pid=$!
trap 'kill -TERM "$watchdog_pid" 2>/dev/null || true' TERM INT
while true; do
  rc=0
  wait "$watchdog_pid" || rc=$?
  if kill -0 "$watchdog_pid" 2>/dev/null; then
    continue
  fi
  break
done
trap - TERM INT
end_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"

python3 - "$out_dir" "$run_stage" "$rc" "$model" "$mode" "$run_cwd" "$worktree_dir" "$worktree_branch" "$worktree_base_sha" "$skip_hook" "$start_ts" "$end_ts" "$conversation_id" "$keep_logs" "$prompt_path" <<'PY'
import fcntl
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

out_dir = Path(sys.argv[1])
run_stage = Path(sys.argv[2])
rc = int(sys.argv[3])
model = sys.argv[4]
mode = sys.argv[5]
run_cwd = sys.argv[6]
wt_dir = sys.argv[7]
wt_branch = sys.argv[8]
wt_base_sha = sys.argv[9]
skip_hook = sys.argv[10]
wall_duration = round(max(0.0, float(sys.argv[12]) - float(sys.argv[11])), 3)
input_conv_id = sys.argv[13]
keep_logs = sys.argv[14] == "1"
prompt_path = Path(sys.argv[15])

if not wt_dir and (run_cwd.startswith("/tmp/agent-wt/") or run_cwd.startswith("/private/tmp/agent-wt/")):
    wt_dir = run_cwd

def read_tail_text(path: Path, max_bytes: int = 16384) -> str:
    if not path.exists():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""

raw_path = run_stage / "raw.json"
stderr_path = run_stage / "stderr.log"
stderr_tail = read_tail_text(stderr_path, max_bytes=16384)

data = None
init_conv_id = ""
last_step_summary = ""
saw_stream_event = False

if raw_path.exists():
    # Stream-parse NDJSON line-by-line to keep peak memory O(single event) even on multi-MB logs.
    with raw_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            ev = obj.get("event")
            if ev == "init":
                saw_stream_event = True
                if obj.get("conversation_id"):
                    init_conv_id = obj.get("conversation_id")
            elif ev == "step_update":
                saw_stream_event = True
                su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
                if not init_conv_id and su.get("conversation_id"):
                    init_conv_id = su.get("conversation_id")
                s_idx = su.get("step_index")
                s_type = su.get("step_type") or ""
                s_tool = su.get("tool_name") or ""
                s_state = su.get("state") or ""
                label = f"{s_type}:{s_tool}" if s_tool else s_type
                last_step_summary = f"step {s_idx} ({label} {s_state})".strip()
            elif ev == "result":
                saw_stream_event = True
                if isinstance(obj.get("result"), dict):
                    data = obj["result"]
            elif ev is None and not saw_stream_event and ("response" in obj or ("status" in obj and "conversation_id" in obj)):
                # Backward-compatible fallback for legacy single-line non-event JSON envelopes only.
                data = obj

    # Bounded fallback for pretty-printed legacy multi-line single JSON envelope (<= 2 MiB).
    if not saw_stream_event and data is None:
        try:
            if 0 < raw_path.stat().st_size <= 2 * 1024 * 1024:
                obj = json.loads(raw_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(obj, dict) and obj.get("event") is None and (
                    "response" in obj or ("status" in obj and "conversation_id" in obj)
                ):
                    data = obj
        except (OSError, json.JSONDecodeError):
            pass

OK_STATUSES = {"OK", "SUCCESS", "SUCCEEDED", "COMPLETED", "DONE"}
missing_terminal_result = not isinstance(data, dict) or len(data) == 0
if missing_terminal_result:
    if rc == 0:
        rc = 1
    conv_id = init_conv_id or input_conv_id
    status = "ERROR"
    response = ""
    error_msg = ""
    cumulative_duration = ""
    num_turns = ""
    finished_reason = ""
    usage = {}
else:
    conv_id = data.get("conversation_id") or init_conv_id or input_conv_id
    raw_status = str(data.get("status") or "").strip()
    raw_status_upper = raw_status.upper()
    response = data.get("response") if isinstance(data.get("response"), str) else ""
    error_msg = str(data.get("error") or "").strip()
    cumulative_duration = data.get("duration_seconds", "")
    num_turns = data.get("num_turns", "")
    finished_reason = data.get("finished_reason") or ""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}

    bad_status = bool(raw_status_upper) and raw_status_upper not in OK_STATUSES
    empty_response = not response.strip()
    if rc == 0 and (bad_status or error_msg or empty_response):
        rc = 124 if raw_status_upper == "TIMEOUT" else 1
        if not error_msg:
            if bad_status:
                error_msg = f"run_agy.sh: terminal result reported status={raw_status}"
            elif empty_response:
                error_msg = "run_agy.sh: terminal result has empty response"
    status = raw_status or ("OK" if rc == 0 else "ERROR")

duration = wall_duration
total_tokens = usage.get("total_tokens")
if total_tokens is None and (usage.get("input_tokens") is not None or usage.get("output_tokens") is not None):
    total_tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)

if not error_msg and rc != 0:
    err_lines = [ln.strip() for ln in stderr_tail.splitlines() if ln.strip()]
    error_msg = err_lines[-1] if err_lines else ""
    if not error_msg and missing_terminal_result:
        error_msg = "run_agy.sh: missing terminal result event in stream-json output"
    if last_step_summary and (rc == 124 or missing_terminal_result):
        error_msg = f"{error_msg} [last_step: {last_step_summary}]".strip()

def classify_failure(exit_code, st, err_text, stderr_str, fin_reason):
    if exit_code == 0 and str(st).upper() in OK_STATUSES:
        return "ok"
    hay = f"{err_text}\n{stderr_str}\n{fin_reason}".lower()
    if exit_code == 124 or any(k in hay for k in ("deadline exceeded", "timed out", "timeout", "print-timeout")):
        return "timeout"
    if any(k in hay for k in ("quota", "resource_exhausted", "rate limit", "rate_limit", "429", "capacity", "insufficient_quota", "usage limit", "credits")):
        return "quota"
    if any(k in hay for k in ("unexpected eof", "eof", "connection reset", "connection refused", "stream reading error", "broken pipe", "dial tcp", "tls", "502", "503", "504", "network")):
        return "network"
    return "error"

failure_kind = classify_failure(rc, status, error_msg, stderr_tail, finished_reason)

stage_result_path = run_stage / "result.txt"
run_id = run_stage.name.lstrip(".").replace("run.", "", 1) or str(os.getpid())
per_run_result_path = out_dir / f"result.{run_id}.txt"
latest_result_path = out_dir / "result.txt"
# Only publish response text to result.txt on clean success; on failure wipe stale result.txt
# while preserving raw.json + stderr.log for diagnostics.
publish_text = response if rc == 0 else ""
stage_result_path.write_text(publish_text, encoding="utf-8")
result_bytes = stage_result_path.stat().st_size

meta = {
    "exit": rc,
    "status": status,
    "failure_kind": failure_kind,
    "conversation_id": conv_id,
    "model": model,
    "mode": mode,
    "cwd": run_cwd,
    "worktree_dir": wt_dir,
    "worktree_branch": wt_branch,
    "base_sha": wt_base_sha,
    "skip_java_hook": skip_hook == "1",
    "duration_seconds": duration,
    "cumulative_duration_seconds": cumulative_duration,
    "num_turns": num_turns,
    "finished_reason": finished_reason,
    "last_step": last_step_summary,
    "usage": usage,
    "error": error_msg,
    "deliverable_id": os.environ.get("FLOW_DELIVERABLE_ID", "").strip() or None,
    "flow_stage": os.environ.get("FLOW_STAGE", "").strip() or None,
    "result_bytes": result_bytes,
    "result_dir": str(out_dir),
    "result_file": str(per_run_result_path),
}
meta_text = json.dumps(meta, ensure_ascii=False, indent=2)
(run_stage / "meta.json").write_text(meta_text, encoding="utf-8")

def atomic_copy_to(src: Path, dst: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(str(src), tmp_name)
        os.replace(tmp_name, str(dst))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

# Publish an immutable per-run result file (reported as result_file=) plus latest result.txt alias
# atomically under flock so concurrent runs sharing --out-dir cannot overwrite each other's result_file.
lock_path = out_dir / ".publish.flock"
with lock_path.open("a+", encoding="utf-8") as lkf:
    fcntl.flock(lkf.fileno(), fcntl.LOCK_EX)
    try:
        atomic_copy_to(stage_result_path, per_run_result_path)
        atomic_copy_to(stage_result_path, latest_result_path)
        atomic_copy_to(run_stage / "meta.json", out_dir / "meta.json")
        if prompt_path == run_stage / "prompt.txt" and prompt_path.exists():
            atomic_copy_to(prompt_path, out_dir / "prompt.txt")
        if rc != 0 or keep_logs or result_bytes == 0:
            if raw_path.exists():
                atomic_copy_to(raw_path, out_dir / "raw.json")
            if stderr_path.exists():
                atomic_copy_to(stderr_path, out_dir / "stderr.log")
        else:
            (out_dir / "raw.json").unlink(missing_ok=True)
            (out_dir / "stderr.log").unlink(missing_ok=True)
    finally:
        fcntl.flock(lkf.fileno(), fcntl.LOCK_UN)

def kv(k, v):
    if v is not None and v != "":
        print(f"{k}={v}")

kv("exit", rc)
kv("status", status)
kv("failure_kind", failure_kind)
kv("conversation_id", conv_id)
kv("model", model)
kv("mode", mode)
kv("cwd", run_cwd)
kv("worktree_dir", wt_dir)
kv("worktree_branch", wt_branch)
kv("base_sha", wt_base_sha)
kv("duration_seconds", duration)
kv("num_turns", num_turns)
kv("input_tokens", usage.get("input_tokens"))
kv("cache_read_tokens", usage.get("cache_read_tokens"))
kv("output_tokens", usage.get("output_tokens"))
kv("total_tokens", total_tokens)
kv("finished_reason", finished_reason)
kv("result_bytes", result_bytes)
kv("result_dir", out_dir)
kv("result_file", per_run_result_path)
if error_msg:
    kv("error", error_msg.splitlines()[0][:240])
PY

# Always read this run's private meta.json & result.txt so concurrent --out-dir runs cannot interfere.
if [[ -f "$run_stage/meta.json" ]]; then
  rc="$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1])).get("exit", 1)))' "$run_stage/meta.json" 2>/dev/null || echo 1)"
fi

if [[ -f "$STATS_BIN" && -f "$run_stage/meta.json" ]]; then
  resumed_flag=()
  [[ -n "$conversation_id" ]] && resumed_flag=(--resumed)
  python3 "$STATS_BIN" record --meta "$run_stage/meta.json" --runner agy ${resumed_flag[@]+"${resumed_flag[@]}"} >/dev/null 2>&1 || true
fi

# Atomically persist this run's private result.txt to --save-result only on clean non-empty success.
if [[ -n "$save_result" && "$rc" -eq 0 && -s "$run_stage/result.txt" ]]; then
  save_dir="$(dirname "$save_result")"
  mkdir -p "$save_dir"
  save_tmp="$(mktemp "$save_dir/.save-result.XXXXXX")"
  if cp "$run_stage/result.txt" "$save_tmp" && mv -f "$save_tmp" "$save_result"; then
    echo "saved_result=$save_result"
  else
    rm -f "$save_tmp"
  fi
fi

exit "$rc"
